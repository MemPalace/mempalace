"""Fast semantic index powered by local `embeddinggemma-2` (`http://127.0.0.1:8011/v1`).

Embeds all MemPalace production functions, files, open PRs, open issues, and recent
develop commits in ~1.5 seconds (~900 docs/sec) to provide:
1. Semantic PR<->Issue & duplicate PR candidate retrieval (replaces crude lexical pre-filter)
2. Semantic Issue->File retrieval across all repository modules
3. Existing-helper & sibling-handler lookup for PR diffs (surfaces duplicated helpers
   like `fsio.atomic_write_json` or adjacent sibling handlers for Neon wave audits)
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

from tools.pipeline.core.ast_index import RepoASTIndex
from tools.pipeline.core.models import BacklogIssue, BacklogPR
from tools.pipeline.core.ninfer_client import EmbeddingClient, cosine_top_k

logger = logging.getLogger("tools.pipeline.semantic_index")


@dataclass
class HelperMatch:
    added_symbol: str
    existing_file: str
    existing_symbol: str
    signature: str
    similarity: float


class SemanticBacklogIndex:
    """In-memory 768-dim cosine index backed by local `embeddinggemma-2`."""

    def __init__(
        self,
        ast_index: RepoASTIndex,
        embed_client: Optional[EmbeddingClient] = None,
    ):
        self.ast_index = ast_index
        self.embed_client = embed_client or EmbeddingClient()
        self.available = False

        # Symbol index (all production functions/classes in mempalace/)
        self.symbol_entries: list[tuple[str, str, str]] = []  # (file, symbol, signature)
        self.symbol_vecs: list[list[float]] = []

        # File index (all production files in mempalace/ + crates/)
        self.file_paths: list[str] = []
        self.file_vecs: list[list[float]] = []

        # Backlog indexes
        self.pr_numbers: list[int] = []
        self.pr_vecs: list[list[float]] = []
        self.pr_vec_by_num: dict[int, list[float]] = {}

        self.issue_numbers: list[int] = []
        self.issue_vecs: list[list[float]] = []
        self.issue_vec_by_num: dict[int, list[float]] = {}

        self.commit_lines: list[str] = []
        self.commit_vecs: list[list[float]] = []

    def ensure_repo_indexed(self) -> bool:
        """Probe embeddinggemma-2 and embed repo files + production symbols once."""
        if self.available and self.file_vecs:
            return True
        probe = self.embed_client.probe()
        if not probe.ok:
            logger.info("embeddinggemma-2 unavailable (%s); semantic index disabled", probe.error)
            self.available = False
            return False

        self.ast_index.ensure_built()

        # 1. Embed production files with their exported symbols
        file_texts: list[str] = []
        self.file_paths.clear()
        for fp in sorted(f for f in self.ast_index.file_symbols if f.startswith("mempalace/")):
            syms = [s.name for s in self.ast_index.file_symbols[fp] if s.kind != "method"][:16]
            self.file_paths.append(fp)
            file_texts.append(f"file: {fp} | symbols: {', '.join(syms)}")
        for rf in self.ast_index.rust_files:
            self.file_paths.append(rf)
            file_texts.append(f"rust file: {rf}")

        # 2. Embed top-level production functions/classes/methods for helper/sibling discovery
        sym_texts: list[str] = []
        self.symbol_entries.clear()
        for fp in sorted(f for f in self.ast_index.file_symbols if f.startswith("mempalace/")):
            for sym in self.ast_index.file_symbols[fp]:
                if sym.name.startswith("__") and sym.name.endswith("__"):
                    continue
                self.symbol_entries.append((fp, sym.name, sym.signature))
                sym_texts.append(f"{fp}::{sym.name} | {sym.signature}")

        try:
            self.file_vecs = self.embed_client.embed_texts(file_texts)
            self.symbol_vecs = self.embed_client.embed_texts(sym_texts)
            self.available = True
            return True
        except Exception as exc:
            logger.warning("Failed embedding repo index: %s", exc)
            self.available = False
            return False

    def index_backlog(
        self,
        prs: list[BacklogPR],
        issues: list[BacklogIssue],
        recent_commits: list[str],
    ) -> bool:
        """Embed all open PRs, open issues, and recent develop commits in ~1 second."""
        if not self.ensure_repo_indexed():
            return False
        try:
            self.pr_numbers = [p.number for p in prs]
            pr_texts = [
                f"PR #{p.number}: {p.title}\nFiles: {', '.join(p.files[:12])}\n{p.body[:500]}"
                for p in prs
            ]
            self.pr_vecs = self.embed_client.embed_texts(pr_texts)
            self.pr_vec_by_num = dict(zip(self.pr_numbers, self.pr_vecs))

            self.issue_numbers = [i.number for i in issues]
            issue_texts = [
                f"Issue #{i.number}: {i.title}\nLabels: {', '.join(i.labels)}\n{i.body[:600]}"
                for i in issues
            ]
            self.issue_vecs = self.embed_client.embed_texts(issue_texts)
            self.issue_vec_by_num = dict(zip(self.issue_numbers, self.issue_vecs))

            self.commit_lines = list(recent_commits)
            self.commit_vecs = (
                self.embed_client.embed_texts(self.commit_lines) if self.commit_lines else []
            )
            return True
        except Exception as exc:
            logger.warning("Failed embedding backlog: %s", exc)
            return False

    def top_prs_for_issue(
        self,
        issue_num: int,
        top_k: int = 10,
        min_score: float = 0.45,
    ) -> list[tuple[int, float]]:
        qvec = self.issue_vec_by_num.get(issue_num)
        if not qvec or not self.pr_vecs:
            return []
        hits = cosine_top_k(qvec, self.pr_vecs, top_k=top_k, min_score=min_score)
        return [(self.pr_numbers[idx], round(score, 4)) for idx, score in hits]

    def top_commits_for_issue(
        self,
        issue_num: int,
        top_k: int = 6,
        min_score: float = 0.45,
    ) -> list[tuple[str, float]]:
        qvec = self.issue_vec_by_num.get(issue_num)
        if not qvec or not self.commit_vecs:
            return []
        hits = cosine_top_k(qvec, self.commit_vecs, top_k=top_k, min_score=min_score)
        return [(self.commit_lines[idx], round(score, 4)) for idx, score in hits]

    def top_files_for_issue(
        self,
        issue_num: int,
        top_k: int = 12,
        min_score: float = 0.35,
    ) -> list[tuple[str, float]]:
        qvec = self.issue_vec_by_num.get(issue_num)
        if not qvec or not self.file_vecs:
            return []
        hits = cosine_top_k(qvec, self.file_vecs, top_k=top_k, min_score=min_score)
        return [(self.file_paths[idx], round(score, 4)) for idx, score in hits]

    def top_similar_prs(
        self,
        pr_num: int,
        top_k: int = 5,
        min_score: float = 0.72,
    ) -> list[tuple[int, float]]:
        qvec = self.pr_vec_by_num.get(pr_num)
        if not qvec or not self.pr_vecs:
            return []
        hits = cosine_top_k(qvec, self.pr_vecs, top_k=top_k + 1, min_score=min_score)
        return [
            (self.pr_numbers[idx], round(score, 4))
            for idx, score in hits
            if self.pr_numbers[idx] != pr_num
        ][:top_k]

    def find_similar_helpers_for_diff(
        self,
        diff_text: str,
        changed_files: list[str],
        *,
        top_k: int = 5,
        min_score: float = 0.65,
    ) -> list[HelperMatch]:
        """Find existing repo helpers / sibling handlers similar to newly added functions in a diff."""
        if not self.ensure_repo_indexed() or not self.symbol_vecs:
            return []

        # Extract newly added `def ...` signatures from `+` diff lines
        added_defs: list[tuple[str, str]] = []
        for line in diff_text.splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            m = re.match(r"^\+\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]*)\)", line)
            if m:
                name = m.group(1)
                if name.startswith("test_") or (name.startswith("__") and name.endswith("__")):
                    continue
                sig = f"def {name}({m.group(2).strip()[:120]})"
                added_defs.append((name, sig))

        if not added_defs:
            return []

        changed_set = {f.replace("\\", "/") for f in changed_files}
        queries = [f"{name} | {sig}" for name, sig in added_defs[:8]]
        try:
            qvecs = self.embed_client.embed_texts(queries)
        except Exception as exc:
            logger.warning("Helper similarity embed failed: %s", exc)
            return []

        matches: list[HelperMatch] = []
        seen: set[tuple[str, str]] = set()
        for (added_name, _sig), qvec in zip(added_defs[:8], qvecs):
            hits = cosine_top_k(qvec, self.symbol_vecs, top_k=6, min_score=min_score)
            for idx, score in hits:
                fp, existing_sym, existing_sig = self.symbol_entries[idx]
                if fp in changed_set:
                    continue  # Skip symbols inside the same edited file
                key = (fp, existing_sym)
                if key in seen:
                    continue
                seen.add(key)
                matches.append(
                    HelperMatch(
                        added_symbol=added_name,
                        existing_file=fp,
                        existing_symbol=existing_sym,
                        signature=existing_sig,
                        similarity=round(score, 3),
                    )
                )

        matches.sort(key=lambda m: m.similarity, reverse=True)
        return matches[:top_k]
