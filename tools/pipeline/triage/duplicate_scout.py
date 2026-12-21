"""Duplicate Scout: detects duplicate issues and clusters using keyword/semantic clustering."""

from __future__ import annotations

import re
from typing import Any, Optional

KNOWN_CLUSTERS = {
    "writer_lease": [
        "writer lease",
        "minealreadyrunning",
        "database is locked",
        "writer lock",
        "exclusive lock",
        "read-only search operations stop contending",
        "read_only=true",
    ],
    "file_extensions": [
        "custom file extension",
        "file extension",
        "extensions to include",
        "mine .rst",
        "markdown only",
        "readable extensions",
        ".org files",
    ],
    "windows_lock": [
        "windows file lock",
        "permissionerror",
        "winerror 32",
        "cannot remove directory",
        "chroma lock on windows",
    ],
    "case_rename": [
        "case-only rename",
        "case sensitivity",
        "git mv lowercase uppercase",
        "rename drawer case",
    ],
    "pagination": [
        "pagination",
        "paginate diary",
        "past 10k entries",
        "diary read pagination",
        "offset limit overflow",
    ],
}


class DuplicateScout:
    """Detects duplicate issues and clusters of related work."""

    def __init__(self, issues_pool: Optional[list[dict[str, Any]]] = None):
        self.issues_pool = issues_pool or []

    def set_issues_pool(self, pool: list[dict[str, Any]]) -> None:
        self.issues_pool = pool

    def identify_cluster(self, title: str, body: str) -> Optional[str]:
        """Match text against known high-volume issue clusters."""
        text = f"{title} {body}".lower()
        for cluster_id, keywords in KNOWN_CLUSTERS.items():
            for kw in keywords:
                if kw in text:
                    return cluster_id
        return None

    def find_potential_duplicates(
        self,
        target_id: int,
        title: str,
        body: str,
        threshold: float = 0.5,
    ) -> list[tuple[int, float]]:
        """Find other issues in the pool with high token Jaccard similarity."""
        target_tokens = self._tokenize(f"{title} {body}")
        if not target_tokens:
            return []

        matches = []
        for other in self.issues_pool:
            other_id = other.get("number")
            if other_id == target_id:
                continue

            other_title = other.get("title", "")
            other_body = other.get("body", "") or ""
            other_tokens = self._tokenize(f"{other_title} {other_body}")
            if not other_tokens:
                continue

            intersection = target_tokens.intersection(other_tokens)
            union = target_tokens.union(other_tokens)
            sim = len(intersection) / len(union) if union else 0.0

            if sim >= threshold:
                matches.append((other_id, round(sim, 3)))

        matches.sort(key=lambda x: x[1], reverse=True)
        return matches

    @staticmethod
    def _stem(word: str) -> str:
        for suffix in ("ing", "ed", "es", "s"):
            if word.endswith(suffix) and len(word) > len(suffix) + 2:
                return word[: -len(suffix)]
        return word

    @classmethod
    def _tokenize(cls, text: str) -> set[str]:
        words = re.findall(r"\b[a-zA-Z0-9_\-]{3,}\b", text.lower())
        stopwords = {
            "the",
            "and",
            "for",
            "with",
            "this",
            "that",
            "from",
            "when",
            "have",
            "has",
            "not",
            "are",
            "were",
            "error",
            "issue",
            "bug",
        }
        return {cls._stem(w) for w in words if w not in stopwords}
