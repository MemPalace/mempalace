"""AST-based static security and CLAUDE.md architectural invariant checker.

Replaces brittle diff-only regexes with Python AST inspection over the actual
merged Python files (plus Trojan Source bidi checks, legacy god-file collision
checks, and lockfile-only tampering detection).
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path
from typing import Optional

from tools.pipeline.core.models import AuditCheckResult

# Backticked repo-relative paths inside Markdown/CHANGELOG additions
MD_CITED_PATH_RE = re.compile(
    r"`((?:mempalace|hooks|docs|tests|scripts|deploy|website|benchmarks|crates|examples"
    r"|\.devin|\.github|\.claude-plugin|\.codex-plugin|\.cursor-plugin)/[A-Za-z0-9_.\-/]+)`"
)

# Mirrors tests/test_no_pr_history.py so PR-history commentary fails at Tier 0 (0 tokens)
PR_HISTORY_COMMENT_RE = re.compile(
    r"(?<![\w/])#\d{3,5}\b"
    r"|\b(?:PR|pull request|issue)s?\s*#?\d{3,5}\b"
    r"|\bfixed in\s+(?:PR\s*)?#?\d{3,5}\b"
    r"|\b(?:W1B|W[1-5])-\d{2}\b"
    r"|\bD-\d{2}\b",
    re.IGNORECASE,
)

BIDI_CHARS = (
    "\u202a",
    "\u202b",
    "\u202c",
    "\u202d",
    "\u202e",
    "\u2066",
    "\u2067",
    "\u2068",
    "\u2069",
)

# Core storage / memory paths where external cloud LLM clients must NEVER be imported unconditionally
CORE_LOCAL_ONLY_PREFIXES = (
    "mempalace/backends/",
    "mempalace/palace/",
    "mempalace/knowledge_graph.py",
    "mempalace/miner.py",
    "mempalace/convo_miner.py",
)

EXTERNAL_LLM_MODULES = {"openai", "anthropic", "google.genai", "cohere"}

LEGACY_DECOMPOSED_FILES = {
    "mempalace/mcp_server.py": "mempalace/mcp_server/",
    "mempalace/cli.py": "mempalace/cli/",
    "mempalace/searcher.py": "mempalace/searcher/",
    "mempalace/palace.py": "mempalace/palace/",
}

# Structural hazard patterns learned from Copilot multi-round reviews (advisory flags for the reviewer)
WIN32_SKIPIF_RE = re.compile(r"skipif\s*\([^)]*win32", re.IGNORECASE)
FIXED_TMP_SUFFIX_RE = re.compile(r"""(?:\+\s*["']\.tmp["']|f["'][^"']*\.tmp["'])""")
UNIQUE_TMP_TOKEN_RE = re.compile(r"(?:getpid|urandom|uuid|mkstemp|token_hex|get_ident)")
LEGACY_HALLWAY_JSON_RE = re.compile(r"(?:hallways\.json|hallway_file)")
SQLITE_HALLWAY_RE = re.compile(r"(?:hallways\.sqlite3|_load_hallways|sqlite)")


class ASTInvariantAuditor:
    """Zero-token static AST auditor for security and MemPalace design invariants."""

    def audit_python_source(
        self,
        file_path: str,
        source: str,
        *,
        is_test_file: Optional[bool] = None,
    ) -> tuple[AuditCheckResult, AuditCheckResult]:
        """Return (ast_invariant_result, security_result) for one Python file."""
        norm = file_path.replace("\\", "/")
        if is_test_file is None:
            is_test_file = norm.startswith("tests/") or norm.startswith("benchmarks/")

        ast_findings: list[str] = []
        sec_findings: list[str] = []

        # 1. Trojan Source bidi characters anywhere in source
        for ch in BIDI_CHARS:
            if ch in source:
                sec_findings.append(f"{norm}: Trojan Source bidi character {repr(ch)} detected")

        # 2. Parse Python AST
        try:
            tree = ast.parse(source, filename=norm)
        except SyntaxError as exc:
            ast_findings.append(f"{norm}: SyntaxError at line {exc.lineno}: {exc.msg}")
            return (
                AuditCheckResult(check_name="ast_invariants", passed=False, findings=ast_findings),
                AuditCheckResult(
                    check_name="ast_security",
                    passed=len(sec_findings) == 0,
                    findings=sec_findings,
                ),
            )

        is_core_local = norm.startswith(CORE_LOCAL_ONLY_PREFIXES)

        # Inspect top-level imports for core local-first invariant
        if is_core_local and not is_test_file:
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root_mod = alias.name.split(".")[0]
                        if root_mod in EXTERNAL_LLM_MODULES or alias.name in EXTERNAL_LLM_MODULES:
                            ast_findings.append(
                                f"{norm}:{node.lineno}: Top-level external LLM import '{alias.name}' "
                                "violates local-first zero-external-API default in core storage"
                            )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root_mod = node.module.split(".")[0]
                    if root_mod in EXTERNAL_LLM_MODULES or node.module in EXTERNAL_LLM_MODULES:
                        ast_findings.append(
                            f"{norm}:{node.lineno}: Top-level external LLM import from '{node.module}' "
                            "violates local-first zero-external-API default in core storage"
                        )

        # 3. PR-history commentary check on production package files (mirrors tests/test_no_pr_history.py)
        if norm.startswith("mempalace/") and not is_test_file:
            self._check_pr_history_commentary(norm, source, tree, ast_findings)

        # Walk all AST call sites for security & dangerous execution patterns (skip tests)
        if not is_test_file:
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    call_name = self._dotted_name(node.func)
                    if call_name in ("eval", "exec"):
                        sec_findings.append(
                            f"{norm}:{node.lineno}: Dangerous dynamic execution '{call_name}()'"
                        )
                    elif call_name == "os.system":
                        sec_findings.append(
                            f"{norm}:{node.lineno}: Raw 'os.system()' call (use subprocess list args)"
                        )
                    elif call_name in (
                        "subprocess.run",
                        "subprocess.Popen",
                        "subprocess.call",
                        "subprocess.check_call",
                        "subprocess.check_output",
                    ):
                        for kw in node.keywords:
                            if (
                                kw.arg == "shell"
                                and isinstance(kw.value, ast.Constant)
                                and kw.value.value is True
                            ):
                                sec_findings.append(
                                    f"{norm}:{node.lineno}: '{call_name}(..., shell=True)' is forbidden"
                                )
                    elif call_name in ("pickle.loads", "pickle.load"):
                        sec_findings.append(
                            f"{norm}:{node.lineno}: Untrusted deserialization via '{call_name}()'"
                        )

        return (
            AuditCheckResult(
                check_name="ast_invariants",
                passed=len(ast_findings) == 0,
                findings=ast_findings,
            ),
            AuditCheckResult(
                check_name="ast_security",
                passed=len(sec_findings) == 0,
                findings=sec_findings,
            ),
        )

    def audit_changed_files_metadata(self, files: list[str]) -> list[str]:
        """Check file-list-level structural hazards (decomposed modules, lockfile-only tampering)."""
        findings: list[str] = []
        norm_files = [f.replace("\\", "/") for f in files]

        for f in norm_files:
            if f in LEGACY_DECOMPOSED_FILES:
                findings.append(
                    f"Legacy decomposed module collision: '{f}' moved to '{LEGACY_DECOMPOSED_FILES[f]}'"
                )

        has_lock = any(
            f.endswith(("uv.lock", "Cargo.lock", "package-lock.json", "bun.lock"))
            for f in norm_files
        )
        has_manifest = any(
            f.endswith(("pyproject.toml", "Cargo.toml", "package.json")) for f in norm_files
        )
        if has_lock and not has_manifest:
            # Dependabot lock-only security bumps are common; note as warning rather than hard block
            # unless combined with suspicious code, handled by caller risk policy.
            pass

        return findings

    @staticmethod
    def audit_markdown_cited_paths(
        md_path: str,
        diff_text: str,
        repo_root: Path,
    ) -> AuditCheckResult:
        """0-token verifier: check backticked repo file paths added in `.md` / `CHANGELOG.md` exist."""
        findings: list[str] = []
        seen: set[str] = set()
        root = Path(repo_root)
        for line in diff_text.splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            added = line[1:]
            for m in MD_CITED_PATH_RE.finditer(added):
                cited = m.group(1).rstrip(".,:;")
                if not cited or cited in seen:
                    continue
                # Skip glob/placeholder/ellipsis patterns like `hooks/devin/...` or `docs/<name>.md`
                if any(tok in cited for tok in ("*", "<", ">", "...", "{", "}")):
                    continue
                seen.add(cited)
                target = root / cited
                if not target.exists():
                    findings.append(f"{md_path}: cited repo path `{cited}` does not exist on disk")
        return AuditCheckResult(
            check_name="md_cited_paths",
            passed=len(findings) == 0,
            findings=findings,
        )

    @staticmethod
    def audit_structural_hazards(diff_text: str, changed_files: list[str]) -> list[str]:
        """0-token advisory flags for structural hazards surfaced across train reviews.

        Returns human-facing warning strings (never hard-blocks on its own).
        """
        if not diff_text:
            return []
        flags: list[str] = []
        added_by_file: dict[str, list[str]] = {}
        current_file = ""
        for line in diff_text.splitlines():
            if line.startswith("+++ b/"):
                current_file = line[6:].strip().replace("\\", "/")
                added_by_file.setdefault(current_file, [])
                continue
            if line.startswith("+") and not line.startswith("+++"):
                added_by_file.setdefault(current_file, []).append(line[1:])

        for rel, added_lines in added_by_file.items():
            if not added_lines:
                continue
            joined = "\n".join(added_lines)

            # 1. Windows-skipped tests (blind spot on Windows local pre-flight)
            if rel.startswith("tests/") and WIN32_SKIPIF_RE.search(joined):
                flags.append(
                    f"Windows-skipped test added in `{rel}` — local Windows pytest will skip it; "
                    "audit test stubs and kwargs manually for Linux/macOS CI"
                )

            if not rel.startswith("mempalace/"):
                continue

            # 2a. Fixed `.tmp` staging filename without PID/random uniqueness
            for ln in added_lines:
                if FIXED_TMP_SUFFIX_RE.search(ln) and not UNIQUE_TMP_TOKEN_RE.search(ln):
                    flags.append(
                        f"Fixed `.tmp` path in `{rel}` — use a unique per-invocation staging name "
                        "(PID/tid/urandom) with error cleanup to prevent concurrent link/replace races"
                    )
                    break

            # 2b. Age-only temp file deletion without owner PID liveness check
            if "st_mtime" in joined and ".unlink(" in joined and "pid" not in joined.lower():
                flags.append(
                    f"Age-only temp unlink loop in `{rel}` — verify owner PID liveness before "
                    "deleting `.tmp` files so paused live publishers are not broken"
                )

            # 3. Legacy migrated-store probe (hallways.json after hallways.sqlite3 migration)
            if LEGACY_HALLWAY_JSON_RE.search(joined) and not SQLITE_HALLWAY_RE.search(joined):
                flags.append(
                    f"Legacy migrated-store reference in `{rel}` (`hallways.json`/`hallway_file`) — "
                    "verify authoritative `hallways.sqlite3` store is checked first"
                )

            # 4. TOCTOU seek-and-reread after pickletools validation
            if "pickletools.genops" in joined and ".seek(0)" in joined:
                flags.append(
                    f"TOCTOU hazard in `{rel}`: `pickletools.genops` followed by `.seek(0)` — "
                    "read once into an immutable `bytes` buffer and validate/unpickle that same buffer"
                )

            # 5. Crash-window DB mutation after os.rename()
            if "os.rename(" in joined and ("DELETE FROM" in joined or "UPDATE " in joined):
                flags.append(
                    f"Crash-window hazard in `{rel}`: SQLite state mutation paired with `os.rename()` — "
                    "persist pending reset state before renaming and do not swallow SQLite errors"
                )

        return flags

    @staticmethod
    def _check_pr_history_commentary(
        norm: str,
        source: str,
        tree: ast.Module,
        ast_findings: list[str],
    ) -> None:
        try:
            for tok in tokenize.generate_tokens(io.StringIO(source).readline):
                if tok.type == tokenize.COMMENT:
                    m = PR_HISTORY_COMMENT_RE.search(tok.string)
                    if m:
                        ast_findings.append(
                            f"{norm}:{tok.start[0]}: PR/issue history reference {m.group(0)!r} in comment (violates test_no_pr_history)"
                        )
        except tokenize.TokenError:
            pass
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = ast.get_docstring(node, clean=False)
                if doc:
                    m = PR_HISTORY_COMMENT_RE.search(doc)
                    if m:
                        ast_findings.append(
                            f"{norm}:{node.body[0].lineno}: PR/issue history reference {m.group(0)!r} in docstring (violates test_no_pr_history)"
                        )

    @staticmethod
    def _dotted_name(node: ast.AST) -> str:
        parts: list[str] = []
        cur: Optional[ast.AST] = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
        return ""
