"""
wing_export.py — Export chosen wings as JSONL that is safe to share.

One line per drawer: ``{"id": ..., "content": ..., "metadata": {...}}``, sorted
by drawer id, so a new export of a wing that gained one drawer differs by one
line and a Git diff stays readable.

Private by default. Nothing is exported unless a wing is named, a wing on the
blocklist is never exported, and every string goes through the redaction rules
before it is written. Names match exactly when they share a wing and by every
known spelling when they block one: a near miss may hide a drawer, never leak it.
"""

import json
import os
import re
import sys
from pathlib import Path

from .backends import CollectionNotInitializedError, PalaceNotFoundError
from .config import wing_aliases
from .exporter import _reject_symlink
from .fsio import atomic_publish
from .metadata_types import is_bookkeeping
from .palace import get_collection
from .search_util import known_wings

BLOCKLIST_FILE = "export_blocklist"
PATTERNS_FILE = "redact_patterns"
REDACTED = "[REDACTED]"

_PAGE_SIZE = 1000
_FETCH_SIZE = 500
_LONE_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

# What is scrubbed without any configuration. The ``keep`` group stays, so a
# path still says where it points. Lengths are bounded and starts are anchored
# to keep a drawer full of base64 from turning into quadratic work.
_BUILTIN_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        # Private keys. Drawers are chunks, so a key may start, end or do
        # neither in this one: the last rule takes the lines in between.
        r"(?s)-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z)",
        r"(?s)\A(?:(?!-----BEGIN ).)*?-----END [A-Z ]{0,40}PRIVATE KEY-----",
        r"(?m)(?:^(?=[^\n]*[a-z])(?=[^\n]*[A-Z])[A-Za-z0-9+/]{60,76}={0,2}\r?(?:\n|\Z)){3,}",
        # Keys and tokens with a recognizable shape.
        r"\bsk-(?=[A-Za-z_-]{0,40}\d)[A-Za-z0-9_-]{16,}",
        r"\b(?:(?:gh[pousr]|github_pat|hf)_|(?:glpat|xox[a-z])-)[A-Za-z0-9_-]{16,}",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\bAIza[A-Za-z0-9_-]{35}",
        r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+",
        r"(?i)\b(?P<keep>bearer\s{1,4})(?=[^\s]{0,200}\d)[A-Za-z0-9._~+/=-]{16,}",
        r"(?i)(?P<keep>(?:api[_-]?key|secret|token|passwd|password)[\"']?\s{0,4}[:=]\s{0,4}[\"']?)"
        r"(?!\[REDACTED\])(?=[^\s\"',;&()]{0,200}\d)[^\s\"',;&()]{8,}",
        r"(?P<keep>://[^/\s:@]{1,128}:)(?!\[REDACTED\]@)[^/\s@]{1,256}(?=@)",
        # The account name in a home directory, also in the folder names agents
        # derive from one (``-Users-sam-app``, ``C--Users-sam-app``).
        r"(?P<keep>/Users/|(?<![\w.-])(?:/var|/export)?/home/)(?!\[REDACTED\])[^/\\\s\"'`<>:,;()\[\]{}]+",
        r"(?i)(?P<keep>\b[a-z]:[\\/]{1,2}Users[\\/]{1,2})(?!\[REDACTED\])"
        r"(?:[^\s\\/:*?\"<>|]+(?: [^\s\\/:*?\"<>|]+){0,2}(?=[\\/])|[^\s\\/:*?\"'<>|]+)",
        r"(?P<keep>(?<=[\\/])(?:[A-Za-z]-)?-(?:Users|home)-)(?!\[REDACTED\])[^-/\\\s\"']+",
        # Email addresses, but not the ``git@host`` of a clone URL.
        r"(?<![A-Za-z0-9._%+-])(?!git@)[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9-]{1,63}\.){1,8}[A-Za-z]{2,24}\b",
    )
)


class WingExportError(Exception):
    """The export was refused; nothing was written."""


class Redactor:
    """Replaces every match in strings, however deeply nested, and counts them."""

    def __init__(self, extra_patterns=()):
        # The user's rules see the text as it was filed.
        self._patterns = (*extra_patterns, *_BUILTIN_PATTERNS)
        self.count = 0

    def _replace(self, match):
        if not match.group(0):  # a pattern such as ``x*`` also matches nothing
            return ""
        self.count += 1
        return (match.groupdict().get("keep") or "") + REDACTED

    def __call__(self, value):
        if isinstance(value, str):
            for pattern in self._patterns:
                value = pattern.sub(self._replace, value)
            return value
        if isinstance(value, dict):
            return {key: self(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(item) for item in value]
        return value


def _read_rules(path: Path) -> list:
    """``(line number, text)`` of each rule in a one-per-line file; ``#`` starts a comment.

    A missing file has no rules. One that exists but cannot be read refuses the
    export: going on without it would share what it was written to hold back.
    """
    try:
        # utf-8-sig: a BOM from a Windows editor would spoil the first rule.
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError) as exc:
        raise WingExportError(f"cannot read {path}: {exc}") from exc
    return [
        (number, line)
        for number, line in enumerate(lines, 1)
        if line.strip() and not line.lstrip().startswith("#")
    ]


def load_blocklist(config_dir) -> list:
    """Wing names that are never exported."""
    return [line.strip() for _, line in _read_rules(Path(config_dir) / BLOCKLIST_FILE)]


def load_redact_patterns(config_dir) -> list:
    """The user's compiled redaction patterns."""
    path = Path(config_dir) / PATTERNS_FILE
    patterns = []
    for number, line in _read_rules(path):
        try:
            patterns.append(re.compile(line))
        except re.error as exc:
            raise WingExportError(f"{path}, line {number} is not a valid regex: {exc}") from exc
    return patterns


def is_blocked(wing: str, blocklist) -> bool:
    """Whether ``wing`` is any spelling of a blocked wing."""
    return any(
        wing.casefold() in {alias.casefold() for alias in wing_aliases(entry, known=(wing,))}
        for entry in blocklist
    )


def _wing_drawer_ids(col, wing: str) -> list:
    """Sorted ids of one wing's drawers."""
    ids = []
    offset = 0
    while True:
        page = col.get(where={"wing": wing}, limit=_PAGE_SIZE, offset=offset, include=["metadatas"])
        if not page["ids"]:
            return sorted(set(ids))
        ids.extend(
            drawer_id
            for drawer_id, meta in zip(page["ids"], page["metadatas"])
            if not is_bookkeeping(meta, drawer_id)
        )
        offset += len(page["ids"])


def _wing_drawers(col, wing: str):
    """Yield ``(id, content, metadata)`` in id order, a batch at a time."""
    ids = _wing_drawer_ids(col, wing)
    for start in range(0, len(ids), _FETCH_SIZE):
        batch = ids[start : start + _FETCH_SIZE]
        found = col.get(ids=batch, include=["documents", "metadatas"])
        rows = {
            drawer_id: (doc, meta)
            for drawer_id, doc, meta in zip(found["ids"], found["documents"], found["metadatas"])
        }
        for drawer_id in batch:
            doc, meta = rows.get(drawer_id, (None, None))
            # Deleted or moved to another wing since the ids were listed.
            if meta and meta.get("wing") == wing:
                yield drawer_id, doc or "", meta


def _json_line(record: dict) -> bytes:
    text = json.dumps(record, ensure_ascii=False)
    # A stray source byte is held as a lone surrogate, which UTF-8 cannot carry.
    text = _LONE_SURROGATE_RE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)
    return text.encode("utf-8") + b"\n"


def _write_output(output, write_body) -> None:
    """Run ``write_body`` on stdout, or on a file that appears only when complete."""
    if output is None:
        sys.stdout.flush()
        write_body(sys.stdout.buffer)
        sys.stdout.buffer.flush()
        return
    try:
        _reject_symlink(output, "output file")
    except ValueError as exc:
        raise WingExportError(str(exc)) from exc
    try:
        os.makedirs(os.path.dirname(os.path.abspath(output)), exist_ok=True)
        atomic_publish(output, write_body, binary=True, follow_symlinks=False)
    except OSError as exc:
        raise WingExportError(f"cannot write {output}: {exc}") from exc


def export_wings(palace_path: str, wings, output=None, *, config_dir) -> dict:
    """Write the drawers of ``wings`` as redacted JSONL.

    Args:
        palace_path: Path to the palace directory.
        wings: Exact names of the wings to share.
        output: Target file, or ``None`` for stdout. An existing file is
            replaced only once the export is complete.
        config_dir: Where ``export_blocklist`` and ``redact_patterns`` live.

    Returns:
        Stats dict: ``{"drawers": N, "redactions": N, "wings": {name: N},
        "blocked": [...], "missing": [...]}``

    Raises:
        WingExportError: No wing was named, none could be exported, or a rule
            file is unusable. Nothing is written.
    """
    wings = list(dict.fromkeys(wings))
    if not wings:
        raise WingExportError(
            "name the wings to share with --wing or MEMPALACE_EXPORT_WINGS. "
            "There is no default, so a private wing is never exported by accident."
        )
    blocklist = load_blocklist(config_dir)
    redact = Redactor(load_redact_patterns(config_dir))
    blocked = [wing for wing in wings if is_blocked(wing, blocklist)]
    allowed = [wing for wing in wings if wing not in blocked]
    if not allowed:
        raise WingExportError(
            f"{', '.join(blocked)}: blocked by {Path(config_dir) / BLOCKLIST_FILE}."
        )
    try:
        col = get_collection(palace_path, create=False)
    except (PalaceNotFoundError, CollectionNotInitializedError) as exc:
        raise WingExportError(f"no palace found at {palace_path}.") from exc

    counts = dict.fromkeys(allowed, 0)

    def write_body(stream):
        for wing in sorted(allowed):
            for drawer_id, content, meta in _wing_drawers(col, wing):
                record = {
                    "id": redact(drawer_id),
                    "content": redact(content),
                    "metadata": redact(dict(sorted(meta.items()))),
                }
                stream.write(_json_line(record))
                counts[wing] += 1
        if not any(counts.values()):
            raise WingExportError(f"no drawers in {_describe_missing(allowed, col)}.")

    _write_output(output, write_body)
    missing = [wing for wing, count in counts.items() if not count]
    stats = {
        "drawers": sum(counts.values()),
        "redactions": redact.count,
        "wings": {wing: count for wing, count in counts.items() if count},
        "blocked": blocked,
        "missing": missing,
    }
    _print_summary(stats, output, _describe_missing(missing, col))
    return stats


def _describe_missing(missing, col) -> str:
    """The names, each with the stored spellings the user may have meant."""
    known = known_wings(col)
    parts = []
    for wing in missing:
        similar = [name for name in wing_aliases(wing, known) if name in known and name != wing]
        parts.append(f"{wing} (did you mean {', '.join(similar)}?)" if similar else wing)
    return ", ".join(parts)


def _print_summary(stats: dict, output, missing: str) -> None:
    """Report on stderr, because stdout may be the export itself."""
    lines = [f"  {wing}: {count} drawers" for wing, count in sorted(stats["wings"].items())]
    lines.append(f"\n  Exported {stats['drawers']} drawers, {stats['redactions']} redactions")
    if stats["blocked"]:
        lines.append(f"  Skipped, on the blocklist: {', '.join(stats['blocked'])}")
    if missing:
        lines.append(f"  Skipped, no drawers: {missing}")
    if output is not None:
        lines.append(f"  Output: {output}")
    print("\n".join(lines), file=sys.stderr)
