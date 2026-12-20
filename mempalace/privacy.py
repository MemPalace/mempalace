"""Redaction of ``<private>…</private>`` spans across MemPalace ingestion paths.

Users sometimes mark parts of a prompt or note with ``<private>…</private>``
to indicate that the enclosed text is for the current turn only and must never
be stored in palace drawers, diary entries, or knowledge-graph triples.

This module is intentionally import-light (stdlib only at module import time)
so hooks and miners can call it on every read without adding startup overhead.
"""

from __future__ import annotations

import re
from typing import Optional

PRIVATE_MARKER = "[private]"

# Matches opening ``<private>`` (including optional attributes like
# ``<private reason="secret">``) and closing ``</private>`` tags
# case-insensitively without matching unrelated tags such as ``<private_key>``.
_PRIVATE_TAG_RE = re.compile(r"<(?:private(?:\s[^>]*)?|/private\s*)>", re.IGNORECASE)


def _has_private_tag_pair(text: str) -> bool:
    """Fast O(n) C-level substring pre-check before regex scanning."""
    lower = text.lower()
    return "<private" in lower and "</private" in lower


def redact_private_spans(
    text: str,
    *,
    enabled: bool = True,
    marker: str = PRIVATE_MARKER,
) -> str:
    """Replace ``<private>…</private>`` spans in ``text`` with ``marker``.

    Matching is case-insensitive and spans multiple lines. Nested spans are
    collapsed to a single ``marker`` so inner closing tags cannot leave outer
    private text exposed, while an unclosed opening tag or stray closing tag
    leaves surrounding text untouched.
    """
    if not enabled or not isinstance(text, str) or not text:
        return text
    if not _has_private_tag_pair(text):
        return text

    open_stack: list[int] = []
    spans: list[tuple[int, int]] = []
    for match in _PRIVATE_TAG_RE.finditer(text):
        is_close = match.group(0)[1] == "/"
        if is_close:
            if open_stack:
                spans.append((open_stack.pop(), match.end()))
        else:
            open_stack.append(match.start())

    if not spans:
        return text

    # Sort and merge nested or touching spans so nested <private> blocks
    # collapse cleanly into a single marker.
    spans.sort()
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))

    parts: list[str] = []
    cursor = 0
    for start, end in merged:
        if start > cursor:
            parts.append(text[cursor:start])
        parts.append(marker)
        cursor = end
    if cursor < len(text):
        parts.append(text[cursor:])
    return "".join(parts)


def redact_private_text(
    text: str,
    *,
    config=None,
    enabled: Optional[bool] = None,
    marker: str = PRIVATE_MARKER,
) -> str:
    """Redact ``<private>…</private>`` spans using the configured toggle.

    Fast-paths inputs without a ``<private`` / ``</private`` pair so callers
    in hot loops (miners, hooks, KG writes) pay no config-loading overhead on
    ordinary text.
    """
    if not isinstance(text, str) or not text:
        return text
    if enabled is False:
        return text
    if not _has_private_tag_pair(text):
        return text
    if enabled is None:
        if config is None:
            from .config import MempalaceConfig

            config = MempalaceConfig()
        enabled = bool(getattr(config, "redact_private_spans", True))
    return redact_private_spans(text, enabled=enabled, marker=marker)
