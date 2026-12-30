"""Phase 2 Track 2 AST Context-Packed Patch Compiler (local chat model + `SystemOneDefectGate`).

Eliminates open-ended agentic repo exploration:
1. Packs a surgical 4K-15K token AST context bundle (`ast_index.pack_context_bundle`)
2. Calls the local chat model with strict `json_schema` constrained edits (max 2 retries)
3. Verifies edits in an isolated git worktree with `ruff` + `ast_invariants` + impacted `pytest`
4. Runs Layer 3 `SystemOneDefectGate` (veto-only anti-reward-hacking & invariant screen)
5. Stages locally-verified patch artifacts for human review, or emits a pre-packed
   Review Escalation Packet if the LLM fails after 2 attempts.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Optional

from tools.pipeline.core.ast_index import RepoASTIndex
from tools.pipeline.core.models import BacklogIssue, ContextBundle
from tools.pipeline.core.ninfer_client import NInferClient
from tools.pipeline.core.textio import read_text_lf, write_text_newline
from tools.pipeline.review.ast_invariants import ASTInvariantAuditor
from tools.pipeline.review.systemone_gate import GateDecision, SystemOneDefectGate

logger = logging.getLogger("tools.pipeline.patch_compiler")

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

PATCH_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "commit_title": {"type": "string"},
        "rationale": {"type": "string"},
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "search": {"type": "string"},
                    "replace": {"type": "string"},
                },
                "required": ["file", "search", "replace"],
                "additionalProperties": False,
            },
        },
        "new_test_file": {"type": "string"},
        "new_test_content": {"type": "string"},
    },
    "required": ["commit_title", "rationale", "edits", "new_test_file", "new_test_content"],
    "additionalProperties": False,
}

PATCH_SYSTEM_PROMPT = """You are a surgical Python patch compiler for MemPalace.
Rules:
1. Honor CLAUDE.md: verbatim-always (never summarize/truncate drawers), local-first (no default external API calls or telemetry), Windows-safe file ops.
2. Output minimal, exact search-and-replace edits strictly matching lines in the provided files.
3. Write an honest unit test that exercises the real production function (NEVER mock away the function under test).
4. Do not cite PR/issue numbers in production code comments or docstrings.
Return ONLY JSON conforming to the schema."""


@dataclass
class CompiledPatchResult:
    issue_number: int
    status: str  # "STAGED_FOR_REVIEW" | "VETOED_SYSTEMONE" | "ESCALATE_REVIEW"
    attempts: int
    patch_path: str = ""
    escalation_path: str = ""
    test_summary: str = ""
    systemone_flags: list[str] = field(default_factory=list)
    failure_reason: str = ""


class ASTPatchCompiler:
    """Context-packed LLM patch loop with local worktree verification and System One veto gate."""

    def __init__(
        self,
        *,
        repo_root: Path = REPO_ROOT,
        ast_index: Optional[RepoASTIndex] = None,
        ninfer: Optional[NInferClient] = None,
        ast_auditor: Optional[ASTInvariantAuditor] = None,
        defect_gate: Optional[SystemOneDefectGate] = None,
        max_retries: int = 2,
    ):
        self.repo_root = Path(repo_root)
        self.ast_index = ast_index or RepoASTIndex(repo_root=self.repo_root)
        self.ninfer = ninfer or NInferClient()
        self.ast_auditor = ast_auditor or ASTInvariantAuditor()
        self.defect_gate = defect_gate
        self.max_retries = max(1, max_retries)

    def _git(self, args: list[str], cwd: Optional[Path] = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(cwd or self.repo_root),
        )

    @staticmethod
    def _apply_edits(worktree: Path, patch_spec: dict[str, Any]) -> tuple[bool, list[str], str]:
        root = worktree.resolve()

        def contained_path(rel: str) -> Path | None:
            path = Path(rel)
            if path.is_absolute() or PureWindowsPath(rel).drive or ".." in path.parts:
                return None
            resolved = (root / path).resolve()
            return resolved if resolved.is_relative_to(root) else None

        touched: list[str] = []
        edits = patch_spec.get("edits") or []
        if not edits:
            return False, [], "Model returned empty edits list"

        for edit in edits:
            rel = str(edit["file"]).replace("\\", "/")
            target_path = contained_path(rel)
            if target_path is None:
                return False, [], f"Path traversal rejected: {rel}"
            if not target_path.is_file():
                return False, [], f"Target file does not exist: {rel}"
            content, newline = read_text_lf(target_path)
            search = str(edit["search"]).replace("\r\n", "\n")
            replace = str(edit["replace"]).replace("\r\n", "\n")
            if not search or search not in content:
                return False, [], f"Search block not found in {rel}"
            updated = content.replace(search, replace, 1)
            write_text_newline(target_path, updated, newline)
            if rel not in touched:
                touched.append(rel)

        new_test_file = str(patch_spec.get("new_test_file") or "").strip().replace("\\", "/")
        new_test_content = str(patch_spec.get("new_test_content") or "").strip()
        if new_test_file and new_test_content:
            tpath = contained_path(new_test_file)
            if (
                tpath is None
                or not new_test_file.startswith("tests/")
                or not tpath.is_relative_to(root / "tests")
            ):
                return False, [], f"Test path traversal rejected: {new_test_file}"
            tpath.parent.mkdir(parents=True, exist_ok=True)
            write_text_newline(tpath, new_test_content + "\n")
            if new_test_file not in touched:
                touched.append(new_test_file)

        return True, touched, ""

    def compile_issue(
        self,
        issue: BacklogIssue,
        target_files: list[str],
        *,
        base_ref: str = "develop",
        out_dir: Optional[Path] = None,
    ) -> CompiledPatchResult:
        """Attempt surgical local patch compilation with max 2 retries; escalate cleanly on failure."""
        bundle: ContextBundle = self.ast_index.pack_context_bundle(
            item_type="issue",
            item_number=issue.number,
            title=issue.title,
            body=issue.body,
            target_files=target_files,
        )
        staging_dir = out_dir or (self.repo_root / ".review-logs" / "compiled_patches")
        staging_dir.mkdir(parents=True, exist_ok=True)
        esc_dir = self.repo_root / ".review-logs" / "escalations"
        esc_dir.mkdir(parents=True, exist_ok=True)

        if not bundle.target_files:
            esc_path = self._write_escalation(
                esc_dir, issue, bundle, "No valid target files resolved for AST context bundle"
            )
            return CompiledPatchResult(
                issue_number=issue.number,
                status="ESCALATE_REVIEW",
                attempts=0,
                escalation_path=str(esc_path),
                failure_reason="No target files resolved",
            )

        worktree = self.repo_root / ".worktrees" / f"compile-issue-{issue.number}"
        if worktree.exists():
            self._git(["worktree", "remove", "--force", str(worktree)])
        add_p = self._git(["worktree", "add", "--detach", str(worktree), base_ref])
        if add_p.returncode != 0:
            raise RuntimeError(f"Could not create compile worktree: {add_p.stderr.strip()}")

        last_feedback = ""
        try:
            for attempt in range(1, self.max_retries + 1):
                self._git(["reset", "--hard", base_ref], cwd=worktree)
                self._git(["clean", "-fd"], cwd=worktree)

                prompt = bundle.packed_prompt
                if last_feedback:
                    prompt += f"\n\n## Previous Attempt Failure (Fix This)\n{last_feedback[:2000]}"

                try:
                    patch_spec = self.ninfer.chat_json(
                        PATCH_SYSTEM_PROMPT,
                        prompt,
                        max_tokens=3072,
                        temperature=0.0,
                        reasoning_effort="low",
                        response_schema=PATCH_RESPONSE_SCHEMA,
                    )
                except Exception as exc:
                    last_feedback = f"Model JSON/schema error: {exc}"
                    continue

                ok_apply, touched, apply_err = self._apply_edits(worktree, patch_spec)
                if not ok_apply:
                    last_feedback = apply_err
                    continue

                # Layer 0: AST invariants + ruff
                ast_errors: list[str] = []
                for tf in touched:
                    if tf.endswith(".py") and (worktree / tf).is_file():
                        src = (worktree / tf).read_text(encoding="utf-8", errors="replace")
                        a_res, s_res = self.ast_auditor.audit_python_source(tf, src)
                        ast_errors.extend(a_res.findings + s_res.findings)
                if ast_errors:
                    last_feedback = "AST invariant failure: " + "; ".join(ast_errors[:3])
                    continue

                py_touched = [f for f in touched if f.endswith(".py")]
                if py_touched:
                    subprocess.run(
                        [sys.executable, "-m", "ruff", "format", *py_touched],
                        capture_output=True,
                        cwd=str(worktree),
                    )
                    r_chk = subprocess.run(
                        [sys.executable, "-m", "ruff", "check", *py_touched],
                        capture_output=True,
                        text=True,
                        cwd=str(worktree),
                    )
                    if r_chk.returncode != 0:
                        last_feedback = f"Ruff check failed:\n{r_chk.stdout[:1200]}"
                        continue

                # Run impacted + newly generated tests
                test_targets = sorted(
                    {t for t in bundle.test_files if (worktree / t).is_file()}
                    | {t for t in touched if t.startswith("tests/") and (worktree / t).is_file()}
                )
                test_summary = "No tests discovered"
                if test_targets:
                    p_test = subprocess.run(
                        [sys.executable, "-m", "pytest", *test_targets, "-q"],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        cwd=str(worktree),
                    )
                    if p_test.returncode != 0:
                        last_feedback = (
                            f"pytest failed ({' '.join(test_targets)}):\n"
                            f"{p_test.stdout[-1500:]}\n{p_test.stderr[-500:]}"
                        )
                        continue
                    lines = [ln.strip() for ln in p_test.stdout.splitlines() if ln.strip()]
                    test_summary = lines[-1] if lines else "passed"

                # Capture unified diff (including any untracked new test file)
                self._git(["add", "-N", "."], cwd=worktree)
                diff_text = self._git(["diff"], cwd=worktree).stdout

                # Layer 3: System One veto-only anti-reward-hacking & defect gate (NEVER approves!)
                s1_flags: list[str] = []
                if self.defect_gate is not None:
                    gate_res = self.defect_gate.inspect_diff(
                        f"Issue#{issue.number}", diff_text, touched
                    )
                    s1_flags = list(gate_res.flags)
                    if gate_res.skipped_reason:
                        s1_flags.append(f"SystemOne screen did not run: {gate_res.skipped_reason}")
                    if gate_res.decision == GateDecision.VETO_HARD_DEFECT:
                        last_feedback = (
                            "Layer 3 SystemOne VETO (anti-reward-hacking / invariant breach): "
                            + "; ".join(gate_res.flags)
                        )
                        if attempt == self.max_retries:
                            esc_path = self._write_escalation(
                                esc_dir, issue, bundle, last_feedback, diff_text=diff_text
                            )
                            return CompiledPatchResult(
                                issue_number=issue.number,
                                status="VETOED_SYSTEMONE",
                                attempts=attempt,
                                escalation_path=str(esc_path),
                                systemone_flags=s1_flags,
                                failure_reason=last_feedback,
                            )
                        continue

                # Stage verified patch artifact for blind wave review (never auto-merged!)
                patch_file = staging_dir / f"issue-{issue.number}.patch"
                patch_file.write_text(diff_text, encoding="utf-8")
                return CompiledPatchResult(
                    issue_number=issue.number,
                    status="STAGED_FOR_REVIEW",
                    attempts=attempt,
                    patch_path=str(patch_file),
                    test_summary=test_summary,
                    systemone_flags=s1_flags,
                )

            esc_path = self._write_escalation(esc_dir, issue, bundle, last_feedback)
            return CompiledPatchResult(
                issue_number=issue.number,
                status="ESCALATE_REVIEW",
                attempts=self.max_retries,
                escalation_path=str(esc_path),
                failure_reason=last_feedback[:500],
            )
        finally:
            self._git(["worktree", "remove", "--force", str(worktree)])

    @staticmethod
    def _write_escalation(
        esc_dir: Path,
        issue: BacklogIssue,
        bundle: ContextBundle,
        reason: str,
        diff_text: str = "",
    ) -> Path:
        path = esc_dir / f"issue-{issue.number}.md"
        parts = [
            f"# Review Escalation Packet — Issue #{issue.number}: {issue.title}",
            "",
            f"- **Subsystem**: `{bundle.subsystem}`",
            f"- **Target Files**: {', '.join(f'`{f}`' for f in bundle.target_files) or 'none'}",
            f"- **Impacted Tests**: {', '.join(f'`{t}`' for t in bundle.test_files) or 'none'}",
            f"- **Escalation Reason**: {reason}",
            "",
            "## Pre-Packed AST Context Bundle",
            "",
            bundle.packed_prompt,
        ]
        if diff_text:
            parts.extend(
                ["", "## Last Attempted Diff (Vetoed)", "```diff", diff_text[:6000], "```"]
            )
        path.write_text("\n".join(parts) + "\n", encoding="utf-8")
        return path
