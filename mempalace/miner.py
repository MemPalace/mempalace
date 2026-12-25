#!/usr/bin/env python3
"""
miner.py — Files everything into the palace.

Reads mempalace.yaml from the project directory to know the wing + rooms.
Routes each file to the right room based on content.
Stores verbatim chunks as drawers. No summaries. Ever.
"""

import fnmatch
import hashlib
import logging
import os
import re
import shlex
import stat
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Optional

from . import paths
from ._env import env_str, parse_number
from .collision_scan import CollisionError
from .entity_detector import (
    _apply_known_systems_prepass,
    _entity_blocklist,
    _get_coca_filter,
    _use_english_filters,
)
from .fsio import atomic_write_json, encoding_metadata, move_aside, read_source_text

# Module-level import so tests can patch it as
# ``mempalace.miner.compute_hallways_for_wing``. The integration call
# lives at the end of _mine_impl, alongside the existing
# ``_compute_topic_tunnels_for_wing`` post-mine block.
from .hallways import WingTooLargeForHallways, compute_hallways_for_wing
from .ids import ID_RECIPE, make_drawer_id_from_chunk
from .metadata_types import is_bookkeeping
from .palace import (
    NORMALIZE_VERSION,
    SKIP_DIRS,
    MineValidationError,
    StaleDrawerPurgeFailed,
    _candidate_entity_words,
    _open_collection_or_explain,
    _validate_palace_fts5_after_mine,
    build_closet_lines,
    file_already_mined,
    get_closets_collection,
    get_collection,
    mine_lock,
    mine_palace_lock,
    mine_yield_point,
    open_aaak_collection,
    palace_write_serial,
    prefetch_complete_mtimes,
    print_files_failed,
    purge_file_closets,
    raise_if_files_failed,
    upsert_closet_lines,
    write_file_drawers,
)

# Re-exported: callers and tests import these from the miner.
from .project_config import (  # noqa: F401
    MEMPALACE_PROJECT_FILES,
    PROJECT_CONFIG_FILENAMES,
    find_project_config,
)
from .source_identity import source_directory_identity
from .timeutil import utc_now_iso

logger = logging.getLogger(__name__)


def _path_within_root(path: Path, root: Path) -> bool:
    try:
        path.expanduser().resolve().relative_to(root.expanduser().resolve())
        return True
    except (OSError, ValueError):
        return False


def _read_text_no_follow(filepath: Path, root: Path) -> Optional[tuple[str, float, str]]:
    """``(content, mtime, encoding)`` for a regular file under ``root``, else None.

    The mtime is from the same ``fstat`` that validated the file, so callers
    never need a later ``os.path.getmtime()`` that could observe an append
    (#22). See ``fsio.read_source_text`` for how the bytes are decoded.
    """
    if not _path_within_root(filepath, root):
        return None
    try:
        content, encoding, mtime = read_source_text(filepath, max_bytes=MAX_FILE_SIZE)
    except OSError:
        return None
    return content, mtime, encoding


PHP_EXTENSIONS = {
    # Compound Blade templates such as ``view.blade.php`` are covered by the
    # final ``.php`` suffix.
    ".php",
    ".php3",
    ".php4",
    ".php5",
    ".php7",
    ".php8",
    ".phtml",
    ".phps",
    ".phpt",
    ".inc",
    ".aw",
    ".fcgi",
    ".ctp",
    ".module",
    ".install",
    ".profile",
    ".theme",
    ".engine",
    ".twig",
    ".blade",
    ".tpl",
    ".latte",
    ".volt",
}

READABLE_EXTENSIONS = {
    ".txt",
    ".md",
    ".py",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".json",
    ".jsonl",
    ".yaml",
    ".yml",
    ".html",
    ".css",
    ".java",
    ".go",
    ".rs",
    ".swift",
    ".kt",
    ".kts",
    ".rb",
    ".sh",
    ".csv",
    ".sql",
    ".toml",
    ".tex",
    ".bib",
    # C / C++
    ".c",
    ".h",
    ".cpp",
    ".hpp",
    ".cc",
    ".cxx",
    ".inl",
    # C# / .NET
    ".cs",
    ".csproj",
    ".sln",
    ".razor",
    ".cshtml",
    # Dynamics 365 Business Central (AL language) source.
    ".al",
    # PowerShell scripts, the Windows counterpart of ``.sh`` above.
    ".ps1",
} | PHP_EXTENSIONS

SKIP_FILENAMES = {
    *MEMPALACE_PROJECT_FILES,
    ".gitignore",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
}

# Re-export the shared defaults from ``config`` so legacy callers that
# import ``CHUNK_SIZE`` / ``CHUNK_OVERLAP`` / ``MIN_CHUNK_SIZE`` from
# ``mempalace.miner`` keep working unchanged. Single source of truth
# lives in ``config.DEFAULT_CHUNK_*``.
from .config import (  # noqa: E402  (kept here for the legacy alias)
    DEFAULT_CHUNK_OVERLAP as CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE as CHUNK_SIZE,
    DEFAULT_MIN_CHUNK_SIZE as MIN_CHUNK_SIZE,
)

MAX_FILE_SIZE = 500 * 1024 * 1024  # 500 MB — skip files larger than this.
# A safety rail against pathological generated artifacts (lockfiles not in
# SKIP_FILENAMES, vendored data dumps, etc.). Originally 500 to bound ONNX
# runtime `bad allocation` errors on Windows, but at CHUNK_SIZE=800
# that capped legitimate long-form content (full-text scholarly
# editions, novels) at ~400 KB. The new default leaves two orders of
# magnitude of safety margin against the original lockfile case
# (~1124 chunks for a large `pnpm-lock.yaml`) while not touching
# hand-written prose. Per-ONNX-call exposure is bounded by
# `DRAWER_UPSERT_BATCH_SIZE` (1000 chunks/batch) regardless of this cap,
# so the cap is a per-file admission rail, not a per-batch limit. Lower
# this via `MEMPALACE_MAX_CHUNKS_PER_FILE` or
# `mempalace mine --max-chunks-per-file N` if you hit ONNX bad_alloc on
# Windows; set to 0 to disable the cap entirely.
MAX_CHUNKS_PER_FILE = 50_000
# Long Claude Code sessions and large transcript exports routinely exceed
# 10 MB. The cap exists as a defensive rail against pathological binary
# files, not as a limit on legitimate text. Per-drawer size is bounded
# by CHUNK_SIZE, but larger sources still produce proportionally more
# drawers and therefore more storage, embedding, and processing work —
# and file reads are not streamed (the whole content is loaded into
# memory before chunking), so memory use scales with source size too.


# Extension normalization is shared with the config layer (config.json)
# so every include/exclude source normalizes identically.
from .config import (  # noqa: E402
    normalize_extension_list,
)


def resolve_readable_extensions(
    cli_include: Optional[list] = None,
    cli_exclude: Optional[list] = None,
    project_include: Optional[list] = None,
    project_exclude: Optional[list] = None,
    machine_include: Optional[list] = None,
    machine_exclude: Optional[list] = None,
) -> frozenset:
    """Resolve the effective mineable-extension whitelist.

    Additive, never a replacement: :data:`READABLE_EXTENSIONS` always
    forms the base, ``include`` lists add to it and ``exclude`` lists
    remove from it — there is deliberately no key that replaces the whole
    list, because a pinned copy goes stale the moment upstream adds new
    extensions and silently narrows what gets remembered.

    When layers disagree about one suffix, the most specific layer that
    mentions it decides: CLI flags over the project ``mempalace.yaml``
    over machine-wide ``config.json``. Within a single layer, ``exclude``
    wins over ``include`` for the same suffix (the include is applied
    first, the exclude removes after). A suffix no layer mentions falls
    through to the built-in default.

    All inputs are already-normalized extension lists (see
    :func:`mempalace.config.normalize_extension_list`).
    """
    layers = (
        (cli_include, cli_exclude),
        (project_include, project_exclude),
        (machine_include, machine_exclude),
    )
    decided = {}
    for include, exclude in layers:
        layer = {}
        for ext in include or []:
            layer[ext] = "include"
        for ext in exclude or []:
            layer[ext] = "exclude"
        for ext, decision in layer.items():
            decided.setdefault(ext, decision)
    effective = set(READABLE_EXTENSIONS)
    for ext, decision in decided.items():
        if decision == "include":
            effective.add(ext)
        else:
            effective.discard(ext)
    return frozenset(effective)


def effective_readable_extensions(
    project_dir: str,
    cli_include: Optional[list] = None,
    cli_exclude: Optional[list] = None,
    project_config: Optional[dict] = None,
) -> frozenset:
    """Resolve the effective whitelist for ``project_dir`` from all layers.

    Reads the machine-wide ``config.json`` (via
    :class:`mempalace.config.MempalaceConfig`) and, unless
    ``project_config`` supplies an already-loaded one, the project's
    ``mempalace.yaml``. Invalid values in any layer are reported on
    stderr, never silently ignored. Callers that scan a project before
    mining (``mempalace init``'s single walk) should pass the result to
    :func:`scan_project` as ``readable_extensions`` so the estimate and
    the mine see the same corpus.
    """
    from .config import MempalaceConfig

    if project_config is None:
        project_config = load_config(project_dir)
    palace_config = MempalaceConfig()
    return resolve_readable_extensions(
        cli_include=normalize_extension_list(cli_include, "--include-extension"),
        cli_exclude=normalize_extension_list(cli_exclude, "--exclude-extension"),
        project_include=normalize_extension_list(
            project_config.get("include_extensions"),
            "mempalace.yaml include_extensions",
        ),
        project_exclude=normalize_extension_list(
            project_config.get("exclude_extensions"),
            "mempalace.yaml exclude_extensions",
        ),
        machine_include=palace_config.include_extensions,
        machine_exclude=palace_config.exclude_extensions,
    )


def _resolve_max_chunks_per_file(override: Optional[int] = None) -> int:
    """Resolve the effective per-file chunk cap.

    Precedence: ``override`` (CLI flag) > ``MEMPALACE_MAX_CHUNKS_PER_FILE``
    env var > module-level ``MAX_CHUNKS_PER_FILE`` default. A sentinel
    value of ``0`` (from any source) disables the cap entirely. Negative
    values from either source emit a stderr warning and fall back to the
    module default so a misconfigured ``--max-chunks-per-file=-500`` typo
    (meaning "no, don't lower it that much") does not silently disable
    the cap and OOM on a generated artifact.
    """
    if override is not None:
        if override < 0:
            print(
                f"  ! WARNING: --max-chunks-per-file={override} is negative; "
                f"using default {MAX_CHUNKS_PER_FILE}",
                file=sys.stderr,
            )
            return MAX_CHUNKS_PER_FILE
        return int(override)
    raw = env_str("MEMPALACE_MAX_CHUNKS_PER_FILE")
    if raw is None:
        return MAX_CHUNKS_PER_FILE
    val = parse_number(raw, int)
    if val is None or val < 0:
        print(
            f"  ! WARNING: MEMPALACE_MAX_CHUNKS_PER_FILE={raw!r} is not a non-negative "
            f"integer; using default {MAX_CHUNKS_PER_FILE}",
            file=sys.stderr,
        )
        return MAX_CHUNKS_PER_FILE
    return val


# =============================================================================
# IGNORE MATCHING
# =============================================================================


class GitignoreMatcher:
    """Lightweight matcher for one directory's .gitignore patterns."""

    def __init__(self, base_dir: Path, rules: list):
        self.base_dir = base_dir
        self.rules = rules

    @staticmethod
    def _parse_rules(lines):
        """Parse an iterable of raw pattern strings into a list of rule dicts.

        Shared by :meth:`from_dir` and :meth:`from_patterns` so both paths
        stay in sync with the gitignore parsing semantics.
        """
        rules = []
        for raw_line in lines:
            line = str(raw_line).strip()
            if not line:
                continue

            if line.startswith("\\#") or line.startswith("\\!"):
                line = line[1:]
            elif line.startswith("#"):
                continue

            negated = line.startswith("!")
            if negated:
                line = line[1:]

            anchored = line.startswith("/")
            if anchored:
                line = line.lstrip("/")

            dir_only = line.endswith("/")
            if dir_only:
                line = line.rstrip("/")

            if not line:
                continue

            rules.append(
                {
                    "pattern": line,
                    "anchored": anchored,
                    "dir_only": dir_only,
                    "negated": negated,
                }
            )
        return rules

    @classmethod
    def from_dir(cls, dir_path: Path):
        gitignore_path = dir_path / ".gitignore"
        if not gitignore_path.is_file():
            return None

        try:
            lines = gitignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            return None

        rules = cls._parse_rules(lines)
        if not rules:
            return None
        return cls(dir_path, rules)

    @classmethod
    def from_patterns(cls, base_dir: Path, patterns):
        """Create a matcher from an explicit list of gitignore-inspired pattern strings.

        Supports a gitignore-inspired subset of pattern syntax for
        ``exclude_patterns`` in ``mempalace.yaml``.  Patterns are parsed by
        the same rule parser used for ``.gitignore`` files, so familiar
        constructs (trailing ``/`` for dir-only, leading ``/`` for anchoring,
        ``!`` negation, ``**`` globs) work as expected.  Full gitignore
        semantics are not guaranteed for every edge case.

        ``patterns`` must be a list of strings.  A single string is coerced
        to a one-element list for convenience.  Non-string entries are
        converted via ``str()``.
        """
        if isinstance(patterns, str):
            patterns = [patterns]
        rules = cls._parse_rules(patterns)
        if not rules:
            return None
        return cls(base_dir, rules)

    def matches(self, path: Path, is_dir: bool = None):
        try:
            relative = path.relative_to(self.base_dir).as_posix().strip("/")
        except ValueError:
            return None

        if not relative:
            return None

        if is_dir is None:
            is_dir = path.is_dir()

        ignored = None
        for rule in self.rules:
            if self._rule_matches(rule, relative, is_dir):
                ignored = not rule["negated"]
        return ignored

    def _rule_matches(self, rule: dict, relative: str, is_dir: bool) -> bool:
        pattern = rule["pattern"]
        parts = relative.split("/")
        pattern_parts = pattern.split("/")

        if rule["dir_only"]:
            target_parts = parts if is_dir else parts[:-1]
            if not target_parts:
                return False
            if rule["anchored"] or len(pattern_parts) > 1:
                return self._match_from_root(target_parts, pattern_parts)
            return any(fnmatch.fnmatch(part, pattern) for part in target_parts)

        if rule["anchored"] or len(pattern_parts) > 1:
            return self._match_from_root(parts, pattern_parts)

        return any(fnmatch.fnmatch(part, pattern) for part in parts)

    def _match_from_root(self, target_parts: list, pattern_parts: list) -> bool:
        """Whether ``pattern_parts`` matches a prefix of ``target_parts``.

        ``**`` spans zero or more path segments. A pattern that is consumed
        before the path is matches (an ignored directory covers everything
        under it); a path that is consumed first matches only if what is
        left of the pattern is all ``**``.

        Solved as a table over (path index, pattern index), so the cost is
        the product of the two lengths. The obvious recursion branches on
        every ``**`` and is exponential in the number of ``**`` segments: a
        ``.gitignore`` line of a dozen of them, in a repository the user
        only cloned, kept ``mempalace mine`` busy for minutes.
        """
        # Adjacent ``**`` segments mean the same as one.
        pattern = [
            part
            for index, part in enumerate(pattern_parts)
            if not (part == "**" and index and pattern_parts[index - 1] == "**")
        ]
        n, m = len(target_parts), len(pattern)
        # match[i][j]: target_parts[i:] is matched by pattern[j:].
        match = [[False] * (m + 1) for _ in range(n + 1)]
        for i in range(n + 1):
            match[i][m] = True
        for j in range(m - 1, -1, -1):
            match[n][j] = pattern[j] == "**" and match[n][j + 1]
        for i in range(n - 1, -1, -1):
            segment = target_parts[i]
            for j in range(m - 1, -1, -1):
                part = pattern[j]
                if part == "**":
                    match[i][j] = match[i][j + 1] or match[i + 1][j]
                else:
                    match[i][j] = fnmatch.fnmatch(segment, part) and match[i + 1][j + 1]
        return match[0][0]


def load_gitignore_matcher(dir_path: Path, cache: dict):
    """Load and cache one directory's .gitignore matcher."""
    if dir_path not in cache:
        cache[dir_path] = GitignoreMatcher.from_dir(dir_path)
    return cache[dir_path]


def _repo_common_dir(project_path: Path) -> Optional[Path]:
    """Resolve the Git directory holding a checkout's shared exclude file."""
    git_dir = project_path / ".git"
    if git_dir.is_file():
        marker = git_dir.read_text(encoding="utf-8", errors="surrogateescape").strip()
        if not marker.startswith("gitdir:") or not marker[7:].strip():
            return None
        git_dir = project_path / marker[7:].strip()
    elif not git_dir.is_dir():
        return None
    try:
        common = (
            (git_dir / "commondir").read_text(encoding="utf-8", errors="surrogateescape").strip()
        )
    except FileNotFoundError:
        return git_dir
    return git_dir / common if common else None


def load_repo_exclude_matcher(project_path: Path, cache: dict):
    """Cache common Git excludes, anchored at the checkout's project root.

    Linked worktrees point to their administration directory through a
    ``.git`` file, then to the shared Git directory through ``commondir``.
    Its exclude patterns have lower precedence than per-directory gitignores.
    The tuple cache key keeps these rules separate from directory matchers.
    """
    cache_key = (project_path, "git_info_exclude")
    if cache_key not in cache:
        try:
            common = _repo_common_dir(project_path)
            lines = (
                (common / "info" / "exclude").read_text(encoding="utf-8", errors="surrogateescape")
                if common is not None
                else ""
            )
        except OSError:
            cache[cache_key] = None
        else:
            cache[cache_key] = GitignoreMatcher.from_patterns(project_path, lines.splitlines())
    return cache[cache_key]


def is_gitignored(path: Path, matchers: list, is_dir: bool = False) -> bool:
    """Apply active .gitignore matchers in ancestor order; last match wins."""
    ignored = False
    for matcher in matchers:
        decision = matcher.matches(path, is_dir=is_dir)
        if decision is not None:
            ignored = decision
    return ignored


def should_skip_dir(dir_path: Path) -> bool:
    """Skip known generated/cache directories before gitignore matching.

    Takes the full directory path so layout-dependent cases can be detected:

    - Any directory whose basename is in ``SKIP_DIRS`` (e.g. ``.worktrees``),
      or ends in ``.egg-info``, is skipped outright.
    - A ``worktrees`` directory is skipped ONLY when it sits directly under a
      ``.claude`` directory (``<project>/.claude/worktrees/``). That is the
      Claude Code worktree layout containing duplicate checkouts. A
      genuine ``src/worktrees`` Python package is NOT under ``.claude`` and
      still mines.
    - Python environments are recognised by their contents, not their name:
      a directory holding ``pyvenv.cfg`` (PEP 405 virtualenv), ``conda-meta/``
      (conda env) or the legacy virtualenv (< 20) layout is skipped whatever
      it is called, while ``env/`` or ``venv/`` without them (e.g.
      ``env/prod/`` Terraform) still mines.
    - A virtualenv created inside a source folder (``python -m venv .`` or
      ``virtualenv .`` next to the user's own files) is not skipped whole:
      only its internals (``bin/``, ``lib/``, ``include/``, ``Scripts/``,
      ...) are pruned, and the folder's own files still mine.
    - A directory that cannot be inspected is never treated as an
      environment; ``os.walk`` then skips it if it cannot be listed.
    """
    dirname = dir_path.name
    if dirname in _ENV_INTERNAL_DIRS and _is_python_environment(dir_path.parent):
        return True
    if dirname in _CONTENT_CHECKED_ENV_DIRS:
        return _is_dedicated_python_environment(dir_path)
    if dirname in SKIP_DIRS or dirname.endswith(".egg-info"):
        return True
    if dirname == "worktrees" and dir_path.parent.name == ".claude":
        return True
    return _is_dedicated_python_environment(dir_path)


# Names in ``SKIP_DIRS`` that are common for real content too, so the miner
# skips them only when they hold a Python environment.
_CONTENT_CHECKED_ENV_DIRS = frozenset({"env", "venv"})

# Top-level entries that venv, virtualenv (old and new) and uv write into an
# environment. A virtualenv holding nothing else is a dedicated environment
# and is skipped whole; any other entry is the user's own content.
_VENV_OWN_ENTRIES = frozenset(
    {
        "pyvenv.cfg",
        ".gitignore",
        "CACHEDIR.TAG",
        ".lock",
        "pip-selfcheck.json",
        "bin",
        "Scripts",
        "lib",
        "Lib",
        "lib64",
        "include",
        "Include",
        "local",
        "share",
        "etc",
        "man",
        "tcl",
        "lib-python",
        "lib_pypy",
        "site-packages",
    }
)

# The environment's own machinery: pruned inside a folder that holds a
# virtualenv next to the user's files.
_ENV_INTERNAL_DIRS = frozenset(
    {
        "bin",
        "Scripts",
        "lib",
        "Lib",
        "lib64",
        "include",
        "Include",
        "tcl",
        "lib-python",
        "lib_pypy",
        "site-packages",
        "conda-meta",
    }
)


def _is_dedicated_python_environment(dir_path: Path) -> bool:
    """True for a Python environment that holds nothing but itself.

    A conda env is always treated as dedicated: its top level (interpreter,
    DLLs, licence files, ``ssl/``, ``man/`` ...) varies too much by platform
    and package to tell apart from user files. A virtualenv with any
    top-level entry outside
    ``_VENV_OWN_ENTRIES`` sits inside the user's source folder, so it is not
    skipped whole; ``should_skip_dir`` prunes its internals instead.
    """
    try:
        if (dir_path / "conda-meta").is_dir():
            return True
        if not _is_python_environment(dir_path):
            return False
        with os.scandir(dir_path) as entries:
            return all(entry.name in _VENV_OWN_ENTRIES for entry in entries)
    except OSError:
        return False


def _is_python_environment(dir_path: Path) -> bool:
    """True for a virtualenv (``pyvenv.cfg``) or conda env (``conda-meta/``).

    virtualenv before 20 wrote no ``pyvenv.cfg``; its environments are
    recognised by an activate script next to a ``site-packages`` directory
    (``bin/activate`` + ``lib/python*/site-packages`` on POSIX,
    ``Scripts/activate`` + ``Lib/site-packages`` on Windows). Both parts
    are required, so a ``bin/`` of project scripts alone is still mined.

    Fails closed: a directory that cannot be inspected (``PermissionError``
    on a mode-000 folder or another user's volume, for instance) is not an
    environment. ``Path.is_file`` / ``is_dir`` raise for those instead of
    returning False, and an uncaught error would abort the whole scan.
    """
    try:
        if (dir_path / "pyvenv.cfg").is_file() or (dir_path / "conda-meta").is_dir():
            return True
        return _is_legacy_virtualenv(dir_path)
    except OSError:
        return False


def _is_legacy_virtualenv(dir_path: Path) -> bool:
    """True for a virtualenv < 20 layout, which has no ``pyvenv.cfg``."""
    if (dir_path / "Scripts" / "activate").is_file() and (
        dir_path / "Lib" / "site-packages"
    ).is_dir():
        return True
    if not (dir_path / "bin" / "activate").is_file():
        return False
    return any(
        site_packages.is_dir() for site_packages in (dir_path / "lib").glob("python*/site-packages")
    )


def normalize_include_paths(include_ignored: list) -> set:
    """Normalize comma-parsed include paths into project-relative POSIX strings."""
    normalized = set()
    for raw_path in include_ignored or []:
        candidate = str(raw_path).strip().strip("/")
        if candidate:
            normalized.add(Path(candidate).as_posix())
    return normalized


def is_exact_force_include(path: Path, project_path: Path, include_paths: set) -> bool:
    """Return True when a path exactly matches an explicit include override."""
    if not include_paths:
        return False

    try:
        relative = path.relative_to(project_path).as_posix().strip("/")
    except ValueError:
        return False

    return relative in include_paths


def is_force_included(path: Path, project_path: Path, include_paths: set) -> bool:
    """Return True when a path or one of its ancestors/descendants was explicitly included."""
    if not include_paths:
        return False

    try:
        relative = path.relative_to(project_path).as_posix().strip("/")
    except ValueError:
        return False

    if not relative:
        return False

    for include_path in include_paths:
        if relative == include_path:
            return True
        if relative.startswith(f"{include_path}/"):
            return True
        if include_path.startswith(f"{relative}/"):
            return True

    return False


def _apply_exclude_patterns_to_prescanned_files(
    files: list, project_path: Path, exclude_patterns: list, include_ignored: list
) -> list:
    """Filter a caller-provided (already-scanned) file list by exclude_patterns.

    scan_project() applies exclude_patterns itself, but a caller that passes
    its own pre-scanned ``files`` list bypasses that -- so callers reusing a
    scan (e.g. the init double-scan) still need per-project exclusions
    applied here. force_include paths are preserved, matching scan_project's
    own precedence.
    """
    include_paths = normalize_include_paths(include_ignored)
    exclude_matcher = GitignoreMatcher.from_patterns(project_path, exclude_patterns)
    if exclude_matcher is None:
        return files
    return [
        file_path
        for file_path in files
        if is_force_included(file_path, project_path, include_paths)
        or exclude_matcher.matches(file_path, is_dir=False) is not True
    ]


def _filter_prescanned_by_extensions(
    files: list, readable_extensions, project_path: Path, include_ignored: list
) -> list:
    """Filter a caller-provided (already-scanned) file list by the whitelist.

    scan_project() applies the extension whitelist itself, but a caller
    that passes its own pre-scanned ``files`` list bypasses that — so a
    scan performed with different include/exclude layers in play (init's
    single walk, a daemon payload) is re-filtered here against the
    effective whitelist. Exact force-included paths keep bypassing the
    filter, exactly as in scan_project.
    """
    include_paths = normalize_include_paths(include_ignored)
    return [
        file_path
        for file_path in files
        if file_path.suffix.lower() in readable_extensions
        or is_exact_force_include(file_path, project_path, include_paths)
    ]


# =============================================================================
# CONFIG
# =============================================================================


def _valid_room_name(value) -> str | None:
    """``value`` as ``sanitize_name`` returns it, or None when it is rejected."""
    from .config import sanitize_name

    try:
        return sanitize_name(value, "room")
    except ValueError:
        return None


def _clean_room_names(rooms: list, source: str) -> list:
    """``rooms`` with names that are safe to store on drawers and print.

    A project config can arrive with a cloned repository, and room names reach
    wake-up text. A rejected name becomes its slug, as ``rooms.py`` does for
    proposed names, and keeps its config spelling as ``match_name``, so files
    route exactly as before and only the stored name changes. With no usable slug
    the room is dropped and its files fall through to the other rooms or
    ``general``. Either way the file is still mined. Only scalars are turned into
    text, because yaml aliases can build a small value whose text form is
    exponentially large.
    """
    clean = []
    for room in rooms:
        raw = room.get("name") if isinstance(room, dict) else None
        name = _valid_room_name(raw)
        if name is None:
            from .rooms import slugify_room

            text = str(raw) if isinstance(raw, (str, int, float)) else ""
            name = _valid_room_name(slugify_room(text)) if text else None
            outcome = f"using '{name}'" if name else "skipping that room"
            shown = ascii(text[:80]) if text else f"of type {type(raw).__name__}"
            print(f"  Invalid room name {shown} in {source}: {outcome}.", file=sys.stderr)
            if name:
                clean.append({**room, "name": name, "match_name": text})
        else:
            clean.append({**room, "name": name})
    return clean


def load_config(project_dir: str) -> dict:
    """Load the project config from ``project_dir``.

    Resolution order is :data:`PROJECT_CONFIG_FILENAMES`: ``mempalace.yaml``,
    ``mempalace.yml``, then the legacy ``mempal.yaml`` and ``mempal.yml``.
    Without any of them the auto-detected defaults are returned.
    """
    import yaml

    resolved_project_dir = Path(project_dir).expanduser().resolve()
    config_path = find_project_config(resolved_project_dir)
    if config_path is None:
        from .config import normalize_wing_name

        # Normalize the dirname-derived fallback wing the same way
        # ``cmd_init`` and ``room_detector_local`` do — otherwise a
        # hyphenated project mined without a yaml file lands under a
        # raw-name wing while ``topics_by_wing`` was keyed under the
        # normalized slug, silently dropping every topic tunnel.
        wing_name = normalize_wing_name(resolved_project_dir.name)
        print(
            f"  No mempalace.yaml found in {resolved_project_dir} "
            f"— using auto-detected defaults (wing='{wing_name}'). "
            "Directories with the same basename will share a wing; "
            "add mempalace.yaml to disambiguate.",
            file=sys.stderr,
        )
        return {
            "wing": wing_name,
            "rooms": [
                {
                    "name": "general",
                    "description": "All project files",
                    "keywords": ["general"],
                }
            ],
        }
    with open(config_path, encoding="utf-8") as f:
        config = yaml.safe_load(f)
    if isinstance(config, dict) and isinstance(config.get("rooms"), list):
        config["rooms"] = _clean_room_names(config["rooms"], config_path.name)
    return config


# =============================================================================
# FILE ROUTING — which room does this file belong to?
# =============================================================================

_TOKEN_SPLIT = re.compile(r"[-_./]+")


def _tokens(value: str) -> set:
    """Split ``value`` into lowercased tokens bounded by ``-``, ``_``, ``.`` or ``/``."""
    return {t for t in _TOKEN_SPLIT.split(value.lower()) if t}


def _name_matches(a: str, b: str) -> bool:
    """Return True when ``a`` and ``b`` match as equal strings or as
    separator-bounded tokens of each other.

    Prevents incidental substring collisions (e.g., ``"views" in "interviews"``)
    that a raw ``in`` check would produce, while preserving the intended
    match for real tokens (e.g., ``"frontend"`` in ``"frontend-app"``).
    """
    a = a.lower()
    b = b.lower()
    if a == b:
        return True
    return b in _tokens(a) or a in _tokens(b)


def _match_name(room: dict) -> str:
    """The spelling ``room`` routes by, which is never a slug made from it.

    A slug can be as short as ``c``, and content scoring would count that letter.
    """
    return room.get("match_name", room["name"])


def detect_room(filepath: Path, content: str, rooms: list, project_path: Path) -> str:
    """
    Route a file to the right room.
    Priority:
    1. Folder path matches a room name
    2. Filename matches a room name or keyword
    3. Content keyword scoring
    4. Fallback: "general"
    """
    relative = str(filepath.relative_to(project_path)).lower()
    filename = filepath.stem.lower()
    content_lower = content[:2000].lower()

    # Priority 1: folder path matches room name or keywords
    path_parts = relative.replace("\\", "/").split("/")
    for part in path_parts[:-1]:  # skip filename itself
        for room in rooms:
            candidates = [_match_name(room).lower()] + [k.lower() for k in room.get("keywords", [])]
            if any(_name_matches(part, c) for c in candidates):
                return room["name"]

    # Priority 2: filename matches room name
    for room in rooms:
        if _name_matches(filename, _match_name(room)):
            return room["name"]

    # Priority 3: keyword scoring from room keywords + name
    scores = defaultdict(int)
    for room in rooms:
        keywords = room.get("keywords", []) + [_match_name(room)]
        for kw in keywords:
            count = content_lower.count(kw.lower())
            scores[room["name"]] += count

    if scores:
        best = max(scores, key=scores.get)
        if scores[best] > 0:
            return best

    return "general"


# =============================================================================
# CHUNKING
# =============================================================================


def chunk_text(
    content: str,
    source_file: str,
    chunk_size: int = None,
    chunk_overlap: int = None,
    min_chunk_size: int = None,
) -> list:
    """
    Split content into drawer-sized chunks.
    Tries to split on paragraph/line boundaries.
    Returns list of {"content": str, "chunk_index": int, "line_start": int, "line_end": int}

    ``line_start`` / ``line_end`` are 1-indexed line numbers in the stripped
    source, giving an approximate locator for where the chunk came from.
    Closet pointers use this to emit ``YYYY-MM-DD:L42-L78`` segments
    so retrieval can jump straight to the right span without opening the
    whole drawer.

    Optional params override module-level defaults when provided.
    """
    if chunk_size is None:
        chunk_size = CHUNK_SIZE
    if chunk_overlap is None:
        chunk_overlap = CHUNK_OVERLAP
    if min_chunk_size is None:
        min_chunk_size = MIN_CHUNK_SIZE

    # Defensive invariant guard. ``MempalaceConfig.chunk_*`` already
    # enforces these and falls back to defaults on bad config.json
    # values, but ``chunk_text`` is a public function — direct callers
    # (tests, library users, future caller paths) might still pass
    # values that would loop forever. Fail fast and loud rather than
    # hang.
    if not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError(f"chunk_size must be a positive int, got {chunk_size!r}")
    if not isinstance(chunk_overlap, int) or chunk_overlap < 0:
        raise ValueError(f"chunk_overlap must be a non-negative int, got {chunk_overlap!r}")
    if chunk_overlap > chunk_size // 2:
        # The windowing loop pulls ``end`` back to a boundary only when that
        # boundary is past ``start + chunk_size // 2`` (the rfind guards below),
        # so a pulled chunk always spans more than ``chunk_size // 2`` chars.
        # ``start = end - chunk_overlap`` therefore advances only while
        # ``chunk_overlap <= chunk_size // 2``; a larger overlap makes ``start``
        # stall or move backward and the loop spins forever on short-line
        # content. The largest safe value is ``chunk_size // 2`` (half,
        # rounded down for odd sizes), which still advances and stays allowed.
        raise ValueError(
            f"chunk_overlap ({chunk_overlap}) must be at most chunk_size // 2 "
            f"({chunk_size // 2}); a larger overlap can loop forever on "
            f"short-line content"
        )
    if not isinstance(min_chunk_size, int) or min_chunk_size < 0:
        raise ValueError(f"min_chunk_size must be a non-negative int, got {min_chunk_size!r}")

    # Clean up
    content = content.strip()
    if not content:
        return []

    chunks = []
    start = 0
    chunk_index = 0

    # Running newline tallies for the 1-indexed (line_start, line_end)
    # locators emitted below. These replace the previous per-chunk
    # ``content.count("\n", 0, pos)`` full-prefix rescans, which were O(pos)
    # each and O(N*K) over K chunks: a 287 MB / ~433k-chunk file scanned
    # ~1.2e14 bytes and ran for days, indistinguishable from a hang.
    # ``start`` and ``end`` each advance monotonically for any
    # ``chunk_overlap < chunk_size // 2`` (the default 800/100 config and
    # every sane override), so counting only the newly-scanned span is O(N)
    # total. Each position sequence keeps its own anchor; a backward step
    # (a paragraph-boundary pull under a pathological near-``chunk_size``
    # overlap, or a negative index) falls back to the exact full-prefix
    # count. That fallback is defensive and does not fire on a terminating
    # mine: the current windowing cannot send a filed chunk's ``start``
    # backward without also entering a pre-existing infinite loop (overlap
    # >= chunk_size // 2), so the else-branches read as uncovered. They keep
    # every value byte-identical to the old form if the windowing ever gains
    # a loop guard that admits backward steps.
    _nl_before_start = 0
    _start_anchor = 0
    _nl_before_end = 0
    _end_anchor = 0

    while start < len(content):
        end = min(start + chunk_size, len(content))

        # Try to break at paragraph boundary
        if end < len(content):
            newline_pos = content.rfind("\n\n", start, end)
            if newline_pos > start + chunk_size // 2:
                end = newline_pos
            else:
                newline_pos = content.rfind("\n", start, end)
                if newline_pos > start + chunk_size // 2:
                    end = newline_pos

        chunk = content[start:end].strip()
        if len(chunk) >= min_chunk_size:
            # 1-indexed line range in the stripped source.
            # Approximate locator (±1 at boundaries is fine for "jump to
            # roughly here"); exact-quote positioning is a future tier.
            # ``str.count`` with bounds (not slicing) still avoids allocating
            # a substring per chunk. The incremental anchors
            # additionally avoid rescanning the whole prefix each time, the
            # actual O(N*K) cost. Two anchors because ``start`` and
            # ``end`` are distinct monotonic sequences; a backward step
            # re-derives the value exactly from position 0.
            if start >= _start_anchor:
                _nl_before_start += content.count("\n", _start_anchor, start)
                _start_anchor = start
                line_start = _nl_before_start + 1
            else:
                line_start = content.count("\n", 0, start) + 1
            if end >= _end_anchor:
                _nl_before_end += content.count("\n", _end_anchor, end)
                _end_anchor = end
                line_end = _nl_before_end + 1
            else:
                line_end = content.count("\n", 0, end) + 1
            chunks.append(
                {
                    "content": chunk,
                    "chunk_index": chunk_index,
                    "line_start": line_start,
                    "line_end": line_end,
                }
            )
            chunk_index += 1

        start = end - chunk_overlap if end < len(content) else end

    return chunks


# =============================================================================
# PALACE — ChromaDB operations
# =============================================================================


_ENTITY_REGISTRY_PATH = str(paths.state_path("known_entities.json"))
_ENTITY_REGISTRY_CACHE: dict = {"mtime": None, "names": frozenset(), "raw": {}}
_ENTITY_EXTRACT_WINDOW = 5000  # chars of content scanned for capitalized words
_ENTITY_METADATA_LIMIT = 25  # max entities packed into the metadata field


def _refresh_known_entities_cache() -> None:
    """Reload ``~/.mempalace/known_entities.json`` into the module cache if
    its mtime changed since the last read. Shared by ``_load_known_entities``
    (flat set) and ``_load_known_entities_raw`` (category dict), so callers
    can pick whichever shape they need without duplicating the mtime-gated
    disk read.
    """
    try:
        mtime = os.path.getmtime(_ENTITY_REGISTRY_PATH)
    except OSError:
        if _ENTITY_REGISTRY_CACHE["mtime"] is not None:
            _ENTITY_REGISTRY_CACHE["mtime"] = None
            _ENTITY_REGISTRY_CACHE["names"] = frozenset()
            _ENTITY_REGISTRY_CACHE["raw"] = {}
        return

    if _ENTITY_REGISTRY_CACHE["mtime"] == mtime:
        return

    names: set = set()
    raw: dict = {}
    try:
        import json

        with open(_ENTITY_REGISTRY_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            raw = data
            for cat_key, cat in data.items():
                # Special wing-keyed map — its inner values are topic
                # names but its outer keys are wings, which must NOT be
                # surfaced as known entities. Pull the topic names out
                # explicitly instead of treating it as a generic category.
                if cat_key == "topics_by_wing" and isinstance(cat, dict):
                    for topic_list in cat.values():
                        if isinstance(topic_list, list):
                            names.update(str(n) for n in topic_list if n)
                    continue
                if isinstance(cat, list):
                    names.update(str(n) for n in cat if n)
                elif isinstance(cat, dict):
                    names.update(str(k) for k in cat.keys() if k)
    except Exception:
        names = set()
        raw = {}

    _ENTITY_REGISTRY_CACHE["mtime"] = mtime
    _ENTITY_REGISTRY_CACHE["names"] = frozenset(names)
    _ENTITY_REGISTRY_CACHE["raw"] = raw


def _load_known_entities() -> frozenset:
    """Flat set of every known entity name (across all categories).

    Cached by mtime; invalidated when the registry file changes.
    """
    _refresh_known_entities_cache()
    return _ENTITY_REGISTRY_CACHE["names"]


def _load_known_entities_raw() -> dict:
    """Full category-dict view of the registry, shape
    ``{"category": ["Name1", ...], ...}``. Cached by mtime.

    Consumed by modules (e.g., fact_checker) that need to reason about
    categories rather than a flat name set. Never returns a mutable
    reference to the cache — callers get a shallow copy.
    """
    _refresh_known_entities_cache()
    return dict(_ENTITY_REGISTRY_CACHE["raw"])


def _set_wing_topics(existing: dict, wing_key: str, topics_for_wing: list, coerce) -> None:
    """Update ``existing['topics_by_wing'][wing_key]`` to the deduped list.

    Replaces (does not union) the wing's topic list — re-running ``init``
    should reflect the user's latest confirmation rather than accumulate
    stale labels. Empty input drops the wing entry; an empty map drops
    the ``topics_by_wing`` key entirely.
    """
    topics_map = existing.get("topics_by_wing")
    if not isinstance(topics_map, dict):
        topics_map = {}
    seen_lower: set = set()
    ordered: list = []
    for n in topics_for_wing:
        name = coerce(n)
        if not name:
            continue
        key = name.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        ordered.append(name)
    if ordered:
        topics_map[wing_key] = ordered
    else:
        topics_map.pop(wing_key, None)
    if topics_map:
        existing["topics_by_wing"] = topics_map
    else:
        existing.pop("topics_by_wing", None)


def _registry_to_merge_into(registry_path) -> Optional[dict]:
    """The registry to merge into, or ``None`` when nothing may be written.

    The merge rewrites the file whole, so folding a read that did not conclude
    into an empty dict is what erased every category the registry held. Only
    ``FileNotFoundError`` establishes that there is no registry here. A
    truncated write, a byte that is not UTF-8, a hand-edit that lost a brace
    and a file this process may not read are four different answers, and none
    of them says the registry was empty.

    A registry that reads but is not a JSON object is renamed aside first, and
    the empty dict returned then starts a fresh one beside its bytes. A
    registry that could not be read at all, or could not be moved aside,
    answers ``None``: what is in memory at that point is one call's entities,
    and writing those over a registry nobody read is how a permission bit
    turns into a lost registry.

    Printed rather than logged: the one caller is ``mempalace init``, which
    configures no logging handler.
    """
    import json as _json

    try:
        raw = registry_path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError as exc:
        print(
            f"  ! Not writing {registry_path}: it exists and could not be read "
            f"({exc}), so it is not overwritten",
            file=sys.stderr,
        )
        return None
    try:
        # ``utf-8-sig`` rather than ``utf-8``: a BOM is what a Windows editor
        # leaves on an otherwise valid registry, and ``json.loads`` on bytes
        # accepts one, so decoding by hand has to accept it too.
        loaded = _json.loads(raw.decode("utf-8-sig"))
    except ValueError:
        # Both failures this catches are ValueErrors: JSONDecodeError for
        # text that is not JSON, UnicodeDecodeError for bytes that are not
        # UTF-8. Catching only the first is what let the second out of this
        # call and into ``mempalace init`` as a traceback.
        loaded = None
    if isinstance(loaded, dict):
        return loaded
    try:
        kept_at = move_aside(registry_path, label="unreadable")
    except OSError as exc:
        print(
            f"  ! Not writing {registry_path}: it does not parse and could not be "
            f"moved aside ({exc}), so it is not overwritten",
            file=sys.stderr,
        )
        return None
    if kept_at is not None:
        print(
            f"  ! Registry at {registry_path} does not parse; "
            f"kept it as {kept_at} and started a new one",
            file=sys.stderr,
        )
    return {}


def add_to_known_entities(entities_by_category: dict, wing: str = None) -> Optional[str]:
    """Union ``entities_by_category`` into ``~/.mempalace/known_entities.json``.

    Accepts ``{category: [names]}`` shape as produced by ``mempalace init``
    and merges into the registry the miner reads at mine time. Existing
    categories are preserved untouched unless also present in the input;
    for categories present in both, entries are unioned case-insensitively
    without changing the on-disk ordering of pre-existing names.

    If a category is stored on-disk as ``{name: code}`` (the alternate
    miner-supported shape, used by dialect-style configs), new names are
    added as keys with ``None`` values so existing code mappings aren't
    overwritten. A later compress pass can assign codes.

    When ``wing`` is provided AND ``entities_by_category`` contains a
    ``topics`` list, those topics are also recorded under
    ``topics_by_wing[wing]`` (case-insensitive dedup, preserving the
    casing of the first observed name). This is the signal source for
    ``palace_graph.compute_topic_tunnels`` at mine time. Topics for a
    wing are *replaced*, not unioned, so a re-run of ``init`` reflects
    the user's latest confirmation rather than accumulating stale labels
    indefinitely.

    The in-process cache is invalidated on write so same-process callers
    (notably ``cmd_init`` → ``cmd_mine`` in sequence) see the update
    immediately instead of waiting for a mtime re-check.

    Returns the registry path as a string for logging, or ``None`` when the
    registry was left alone and nothing was written, so a caller does not
    report an update that did not happen.
    """
    from pathlib import Path as _Path

    registry_path = _Path(_ENTITY_REGISTRY_PATH)
    registry_path.parent.mkdir(parents=True, exist_ok=True)

    # A registry this call cannot merge into is kept rather than written over,
    # and ``None`` here means nothing was written at all.
    existing = _registry_to_merge_into(registry_path)
    if existing is None:
        return None

    def _coerce_name(value):
        if not value:
            return None
        name = str(value)
        return name if name else None

    # Separate the topics_by_wing key from regular categories so we don't
    # treat it as a flat name-list elsewhere in this function.
    topics_for_wing = None
    if wing and isinstance(wing, str) and wing.strip():
        topics_for_wing = entities_by_category.get("topics") or []

    for category, names in entities_by_category.items():
        if category == "topics_by_wing":
            # Reserved key — managed separately below.
            continue
        if not isinstance(names, list) or not names:
            continue
        current = existing.get(category)
        if isinstance(current, list):
            seen_lower = {str(n).lower() for n in current}
            for n in names:
                name = _coerce_name(n)
                if not name:
                    continue
                if name.lower() not in seen_lower:
                    current.append(name)
                    seen_lower.add(name.lower())
        elif isinstance(current, dict):
            seen_lower = {str(name).lower() for name in current}
            for n in names:
                name = _coerce_name(n)
                if not name or name.lower() in seen_lower:
                    continue
                current[name] = None
                seen_lower.add(name.lower())
        else:
            # Missing or unrecognized shape — seed as a fresh list, deduped
            seen: set = set()
            ordered: list = []
            for n in names:
                name = _coerce_name(n)
                if not name:
                    continue
                key = name.lower()
                if key in seen:
                    continue
                seen.add(key)
                ordered.append(name)
            existing[category] = ordered

    if topics_for_wing is not None:
        _set_wing_topics(existing, wing.strip(), topics_for_wing, _coerce_name)

    atomic_write_json(registry_path, existing)

    # Invalidate in-process cache so later calls in the same run see the write.
    _ENTITY_REGISTRY_CACHE["mtime"] = None
    _ENTITY_REGISTRY_CACHE["names"] = frozenset()
    _ENTITY_REGISTRY_CACHE["raw"] = {}

    return str(registry_path)


def get_topics_by_wing() -> dict:
    """Return ``topics_by_wing`` from the global registry as a dict.

    Returns ``{}`` if the registry is missing, malformed, or has no
    ``topics_by_wing`` key. Casing is preserved from disk; callers that
    need case-insensitive comparison should normalize themselves.
    """
    raw = _load_known_entities_raw()
    topics_map = raw.get("topics_by_wing")
    if not isinstance(topics_map, dict):
        return {}
    out: dict = {}
    for wing, topics in topics_map.items():
        if not isinstance(wing, str) or not wing.strip():
            continue
        if isinstance(topics, list):
            cleaned = [str(t) for t in topics if isinstance(t, str) and t.strip()]
            if cleaned:
                out[wing.strip()] = cleaned
    return out


_HALL_KEYWORDS_CACHE = None


def detect_hall(content: str) -> str:
    """Route content to a hall based on keyword scoring.

    Halls connect rooms within a wing — they categorize the TYPE of content
    (emotional, technical, family, etc.) while rooms categorize the TOPIC.
    """
    global _HALL_KEYWORDS_CACHE
    if _HALL_KEYWORDS_CACHE is None:
        from .config import MempalaceConfig

        _HALL_KEYWORDS_CACHE = MempalaceConfig().hall_keywords
    content_lower = content[:3000].lower()

    scores = {}
    for hall, keywords in _HALL_KEYWORDS_CACHE.items():
        score = sum(1 for kw in keywords if kw in content_lower)
        if score > 0:
            scores[hall] = score

    if scores:
        return max(scores, key=scores.get)
    return "general"


def _is_cjk_entity_char(char: str) -> bool:
    # Unicode 17 blocks keep newer Han characters recognized on older Python runtimes.
    codepoint = ord(char)
    return char in "々〆〇〻" or any(
        start <= codepoint <= end
        for start, end in (
            (0x1100, 0x11FF),
            (0x2E80, 0x2EFF),
            (0x302E, 0x302F),
            (0x3040, 0x30FF),
            (0x3130, 0x318F),
            (0x31C0, 0x31FF),
            (0x3400, 0x4DBF),
            (0x4E00, 0x9FFF),
            (0xA960, 0xA97F),
            (0xAC00, 0xD7FF),
            (0xF900, 0xFAFF),
            (0xFF65, 0xFF9F),
            (0xFFA0, 0xFFDC),
            (0x1AFF0, 0x1AFFF),
            (0x1B000, 0x1B16F),
            (0x20000, 0x2A6DF),
            (0x2A700, 0x2EE5F),
            (0x2F800, 0x2FA1F),
            (0x30000, 0x3347F),
        )
    )


def _is_variation_selector(char: str) -> bool:
    return 0xFE00 <= ord(char) <= 0xFE0F or 0xE0100 <= ord(char) <= 0xE01EF


def _extract_entities_for_metadata(content: str) -> str:
    """Extract entity names from content for metadata tagging.

    Combines the user's known-entity registry (cached across calls) with
    capitalized words appearing ≥2 times in the first ``_ENTITY_EXTRACT_WINDOW``
    chars. Filters out the closet stoplist (``When``, ``After``, ``The``, …)
    so sentence-starters don't masquerade as proper nouns.

    Returns semicolon-separated string suitable for ChromaDB metadata
    filtering. The list is truncated to ``_ENTITY_METADATA_LIMIT`` entries
    *before* joining so a name is never cut in half.
    """
    import re

    from .palace import _ENTITY_STOPLIST

    matched: set = set()

    known = _load_known_entities()
    for name in known:
        # Case-insensitive match — mirrors entity_detector.py's init-time
        # behavior so a known entity like "Aya" tags drawers that mention
        # "aya" / "AYA" / "Aya". Without re.IGNORECASE, lowercase mentions
        # in chat transcripts and voice-typed content get silently untagged.
        # CJK text can join names directly to adjacent words or particles.
        # Keep the guard on each non-CJK edge of a mixed-script name.
        left = "" if _is_cjk_entity_char(name[0]) else r"(?<!\w)"
        end = len(name) - 1
        while end > 0 and _is_variation_selector(name[end]):
            end -= 1
        right = "" if _is_cjk_entity_char(name[end]) else r"(?!\w)"
        if re.search(left + re.escape(name) + right, content, re.IGNORECASE):
            matched.add(name)

    from .config import MempalaceConfig

    entity_langs = MempalaceConfig().entity_languages
    entity_stoplist = {w.lower() for w in _ENTITY_STOPLIST} | _entity_blocklist(entity_langs)
    coca_filter = _get_coca_filter() if _use_english_filters(entity_langs) else frozenset()
    window = content[:_ENTITY_EXTRACT_WINDOW]
    # Known-systems compound pre-pass. Detects
    # multi-word product names atomically and masks them from the window so
    # the single-word extraction below doesn't decompose them into their
    # constituent tokens (which would then either get COCA-filtered or
    # appear as wrongly-attributed standalone entities).
    working_window, compound_counts = _apply_known_systems_prepass(window)
    words = _candidate_entity_words(working_window)
    freq: dict = dict(compound_counts)
    for w in words:
        if w.lower() in entity_stoplist:
            continue
        # Drop common English content words
        # ("Code", "Line", "Note", "Phase", …) from per-drawer entity
        # metadata so they don't poison hallways/tunnels/search.
        if w.lower() in coca_filter:
            continue
        freq[w] = freq.get(w, 0) + 1
    for w, c in freq.items():
        if c >= 2 and len(w) > 2:
            matched.add(w)

    if not matched:
        return ""
    # Truncate the *list*, not the joined string — never split a name.
    capped = sorted(matched)[:_ENTITY_METADATA_LIMIT]
    return ";".join(capped)


# ─────────────────────────────────────────────────────────────────────────────
# Content-date extraction
#
# Hierarchy (first match wins):
#   1. Filename — ISO regex on stem, then dateutil fuzzy parse for natural-
#      language formats (handles "April-6th-2011-notes", "Nov-8-2024", etc.)
#   2. YAML frontmatter — date / created / published field
#   3. Content body, first ~10 lines:
#        a. ISO regex (YYYY-MM-DD / YYYY/MM/DD / YYYY.MM.DD)
#        b. Slash dates with locale auto-disambiguation
#           (if any day > 12 appears in the file, lock locale to DD/MM)
#        c. dateutil fuzzy parse for natural-language ("November 8, 2024",
#           "April 6th 2011", "8 Nov 2024", etc.)
#   4. Filesystem mtime (os.path.getmtime)
#   5. None — caller falls back to filed_at
#
# The "approximate locator" philosophy applies: this is a metadata enrichment
# that makes closet pointers honest for content with embedded dates, NOT a
# bulletproof timeline-reconstruction tool. Files with no date markers
# anywhere and no filesystem mtime return None (caller uses filed_at).
# ─────────────────────────────────────────────────────────────────────────────


_ORDINAL_SUFFIX_RE = re.compile(r"\b(\d+)(st|nd|rd|th)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_SLASH_DATE_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")

# Gate for dateutil fallback. A candidate string must match ONE of these
# patterns to be considered a real date — otherwise dateutil's fuzzy mode
# would hallucinate dates from any digit-bearing text (for example
# "tmp_random_file_5" → 2026-05-05, "Version 3.3.6" → 2006-03-03,
# "Tested with 1000 drawers" → 1000-05-22, etc.). The fuzzy=True flag is
# never set — dateutil only runs in strict mode on a substring we've
# already validated.
#
# Three accepted shapes (all require a 4-digit year explicitly):
#   1. Numeric: 4-digit year + separator + 1-2 digit month + separator + 1-2 digit day,
#      for example 2024-11-08, 2024 11 08, 2024/06/15 or 2024.11.08
#   2. Month-name + day + year: "November 8 2024", "Nov 8 2024", "Apr 6 2011"
#   3. Day + month-name + year: "8 November 2024", "8 Nov 2024", "6 April 2011"
#
# Partial dates ("2024-06", "notes.2024", "Nov 8", "April 6") are
# DELIBERATELY rejected — without all three components we'd fall back to
# padding from today's date, which is hallucination, not extraction.
_MONTH_NAME = (
    r"(?:january|february|march|april|may|june|july|august|"
    r"september|october|november|december|"
    r"jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)"
)
_VALID_DATE_RE = re.compile(
    r"(?:"
    # Shape 1: YYYY sep MM sep DD (sep = - / . or whitespace)
    r"\b\d{4}[-/.\s]+\d{1,2}[-/.\s]+\d{1,2}\b"
    r"|"
    # Shape 2: month-name + day + year
    r"\b" + _MONTH_NAME + r"\.?[-\s]+\d{1,2}(?:st|nd|rd|th)?[,\s-]+\d{4}\b"
    r"|"
    # Shape 3: day + month-name + year
    r"\b\d{1,2}(?:st|nd|rd|th)?[-\s]+" + _MONTH_NAME + r"\.?[,\s-]+\d{4}\b"
    r")",
    re.IGNORECASE,
)


def _try_iso_match(text: str) -> Optional[str]:
    """Try to extract YYYY-MM-DD from text via the ISO regex. Returns ISO string or None."""
    m = _ISO_DATE_RE.search(text)
    if not m:
        return None
    try:
        from datetime import date

        return date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
    except (ValueError, TypeError):
        return None


def _try_filename_date(source_file: str) -> Optional[str]:
    """Extract date from filename stem.

    ISO regex first (catches the canonical ``2024-11-08*`` diary pattern).
    Then a strict regex gate (``_VALID_DATE_RE``) screens for complete
    natural-language dates before invoking dateutil. ``fuzzy=True`` is
    NOT used — it hallucinates dates on any digit-bearing input. Junk
    filenames like ``tmp_random_file_5`` or ``notes.2024`` return None
    so the caller falls through to frontmatter / content / mtime.
    """
    try:
        stem = Path(source_file).stem
    except (TypeError, ValueError):
        return None
    if not stem:
        return None

    # ISO direct: "2024-11-08", "2024-11-08-notes", etc.
    iso = _try_iso_match(stem)
    if iso:
        return iso

    # Natural language: "April-6th-2011-notes", "Nov-8-2024", etc.
    # Preprocess: strip ordinals, dashes/underscores → spaces.
    normalized = _ORDINAL_SUFFIX_RE.sub(r"\1", stem).replace("-", " ").replace("_", " ")

    # Gate: require a complete date pattern. Without this, dateutil would
    # accept any digit-bearing junk and fabricate a date.
    m = _VALID_DATE_RE.search(normalized)
    if not m:
        return None

    try:
        from dateutil import parser as dateutil_parser

        # Parse the matched substring only, no fuzzy mode.
        dt = dateutil_parser.parse(m.group(0))
        return dt.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, ImportError):
        return None
    except Exception:
        # dateutil can raise unexpected exceptions on weird input; treat as no match.
        return None


def _try_frontmatter_date(content: str) -> Optional[str]:
    """Extract date from YAML frontmatter date / created / published field.

    Uses ``str.find`` to locate the closing ``\\n---`` delimiter and slices
    the frontmatter directly. The earlier implementation split the entire
    file into lines just to scan the first handful — wasteful on large
    files.
    """
    if not content:
        return None
    stripped = content.lstrip()
    if not stripped.startswith("---"):
        return None

    # Locate the closing "\n---" without materializing a line-list.
    end_pos = stripped.find("\n---", 3)
    if end_pos == -1:
        return None

    frontmatter_text = stripped[3:end_pos].strip()
    if not frontmatter_text:
        return None

    try:
        import yaml

        data = yaml.safe_load(frontmatter_text)
    except Exception:
        return None

    if not isinstance(data, dict):
        return None

    for field in ("date", "created", "published"):
        value = data.get(field)
        if value is None:
            continue
        # yaml.safe_load may parse ISO dates as datetime.date/datetime objects directly.
        if hasattr(value, "strftime"):
            return value.strftime("%Y-%m-%d")
        # Otherwise parse via dateutil.
        try:
            from dateutil import parser as dateutil_parser

            dt = dateutil_parser.parse(str(value))
            return dt.strftime("%Y-%m-%d")
        except (ValueError, OverflowError, ImportError):
            continue
        except Exception:
            continue
    return None


def _try_content_body_date(content: str) -> Optional[str]:
    """Scan first ~10 lines of content body for a date.

    Order within the scan:
      1. ISO regex (highest signal)
      2. Slash dates with locale auto-disambiguation (DD/MM vs MM/DD)
      3. dateutil fuzzy for natural-language ("November 8, 2024" etc.)

    Uses ``str.find`` to skip frontmatter and bounded ``str.split(..., 10)``
    to bound the head extraction — never materializes a full line-list on a
    large file.
    """
    if not content:
        return None

    stripped = content.lstrip()

    # Skip frontmatter if present, using ``find`` instead of full split.
    if stripped.startswith("---"):
        end_fm = stripped.find("\n---", 3)
        if end_fm != -1:
            eol = stripped.find("\n", end_fm + 1)
            if eol != -1:
                stripped = stripped[eol + 1 :]

    # Bounded split — maxsplit=10 caps the work to 10 newline scans rather
    # than splitting the entire file just to look at the first 10 lines.
    head = "\n".join(stripped.split("\n", 10)[:10])
    if not head:
        return None

    # 1. ISO regex — explicit, highest confidence.
    iso = _try_iso_match(head)
    if iso:
        return iso

    # 2. Slash dates with locale auto-disambiguation.
    slash_matches = _SLASH_DATE_RE.findall(head)
    if slash_matches:
        # If any first-number > 12, the locale MUST be DD/MM (otherwise that
        # number couldn't be a month). Lock it for ALL dates in this file.
        is_dd_mm = any(int(m[0]) > 12 for m in slash_matches)
        first = slash_matches[0]
        a, b, y = int(first[0]), int(first[1]), int(first[2])
        if y < 100:
            # Two-digit year — stdlib convention: 70-99 → 19xx, 00-69 → 20xx.
            y = 1900 + y if y >= 70 else 2000 + y
        try:
            from datetime import date

            if is_dd_mm:
                return date(y, b, a).isoformat()
            return date(y, a, b).isoformat()
        except (ValueError, TypeError):
            pass  # Fall through to dateutil fuzzy.

    # 3. dateutil natural-language fallback. Strict regex gate first
    # (no fuzzy=True) — without it, dateutil hallucinates dates from any
    # digit-bearing text. The gate requires a complete year+month+day
    # pattern OR a month-name + day + year combination.
    m = _VALID_DATE_RE.search(head)
    if not m:
        return None
    try:
        from dateutil import parser as dateutil_parser

        dt = dateutil_parser.parse(m.group(0))
        return dt.strftime("%Y-%m-%d")
    except (ValueError, OverflowError, ImportError):
        return None
    except Exception:
        return None


def _try_mtime_date(source_file: str) -> Optional[str]:
    """Filesystem mtime → ISO date."""
    try:
        mtime = os.path.getmtime(source_file)
    except (OSError, TypeError):
        return None
    try:
        return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
    except (OSError, ValueError, OverflowError):
        return None


def _extract_content_date(source_file: str, content: str) -> Optional[str]:
    """Extract a content date from source_file or content.

    Returns ISO 'YYYY-MM-DD' string, or None if no date can be determined.
    See module-level comment block for the full hierarchy + design rationale.
    """
    return _extract_content_date_with_source(source_file, content)[0]


def _extract_content_date_with_source(source_file: str, content: str) -> tuple[Optional[str], str]:
    """Return the inferred date and its evidence source, not verified authorship.

    Preserve the existing extraction precedence. ``unknown`` means no date
    was found; callers must not treat filing time as an extracted date.
    """
    # 1. Filename
    result = _try_filename_date(source_file)
    if result:
        return result, "filename"

    # 2. YAML frontmatter
    result = _try_frontmatter_date(content)
    if result:
        return result, "frontmatter"

    # 3. Content body
    result = _try_content_body_date(content)
    if result:
        return result, "body"

    # 4. Filesystem mtime
    result = _try_mtime_date(source_file)
    if result:
        return result, "mtime"

    # 5. Nothing found — caller falls back to filed_at.
    return None, "unknown"


def _build_drawer_metadata(
    wing: str,
    room: str,
    source_file: str,
    chunk_index: int,
    agent: str,
    content: str,
    source_mtime: Optional[float],
    line_start: Optional[int] = None,
    line_end: Optional[int] = None,
    content_date: Optional[str] = None,
    content_date_source: Optional[str] = None,
    source_dir_ino: Optional[str] = None,
    source_encoding: str = "utf-8",
) -> dict:
    """Build the metadata dict for one drawer without upserting.

    Split out from ``add_drawer`` so ``process_file`` can batch all chunks
    of a file into a single ``collection.upsert`` — one embedding forward
    pass per batch instead of per chunk.

    ``line_start`` / ``line_end`` are optional 1-indexed line
    numbers in the source file. ``content_date`` is the optional ISO date
    extracted from filename / frontmatter / content body / mtime. When
    passed, they're stored in metadata so closet pointers can carry
    "where in the source" + "when the content is from" info. When omitted
    (legacy callers, pre-Tier-6a drawers), the keys are absent from the
    returned dict and downstream code falls back to ``filed_at`` for the
    date and the 3-segment closet pointer format.

    ``content_date_source`` records which extraction tier supplied the
    date: filename, frontmatter, body, or mtime. A supplied date with no
    recorded source is marked ``unknown``, never inferred retroactively.

    ``source_dir_ino`` — the inode of the directory this file was read
    from, as ``source_identity`` takes it. ``sync`` compares it against the
    inode answering at the moment the verdict is formed, so a volume that is
    away, a volume mounted in its place, and a bind mount over it all fail to
    corroborate a removal. ``None`` when the directory could not be stat'ed,
    and the key is then absent, which leaves that drawer exactly where it
    was.

    ``source_encoding`` is the codec the file decoded with; it is stamped
    only when it is not UTF-8.

    ``chunk_total`` (see #21) is stamped by ``write_file_drawers``, not here.
    """
    metadata = {
        "wing": wing,
        "room": room,
        "source_file": source_file,
        "chunk_index": chunk_index,
        "added_by": agent,
        "filed_at": utc_now_iso(),
        "normalize_version": NORMALIZE_VERSION,
        "id_recipe": ID_RECIPE,
    }
    if source_mtime is not None:
        metadata["source_mtime"] = source_mtime
    if line_start is not None:
        metadata["line_start"] = line_start
    if line_end is not None:
        metadata["line_end"] = line_end
    if content_date:
        metadata["content_date"] = content_date
        metadata["content_date_source"] = content_date_source or "unknown"
    if source_dir_ino:
        metadata["source_dir_ino"] = source_dir_ino
    metadata.update(encoding_metadata(source_encoding))
    metadata["hall"] = detect_hall(content)
    entities = _extract_entities_for_metadata(content)
    if entities:
        metadata["entities"] = entities
    return metadata


def add_drawer(
    collection, wing: str, room: str, content: str, source_file: str, chunk_index: int, agent: str
):
    """Add one drawer to the palace.

    Kept for backward compatibility with external callers. In-tree the
    miner uses ``_build_drawer_metadata`` + a batched ``collection.upsert``
    to amortize the embedding model's forward-pass cost across chunks.
    """
    drawer_id = make_drawer_id_from_chunk(wing, room, source_file, chunk_index)
    try:
        source_mtime = os.path.getmtime(source_file)
    except OSError:
        source_mtime = None
    # An external caller's drawer names a source file the same way a mined one
    # does, and ``sync`` decides both by the same rule.
    source_dir_ino = source_directory_identity(source_file)
    metadata = _build_drawer_metadata(
        wing,
        room,
        source_file,
        chunk_index,
        agent,
        content,
        source_mtime,
        source_dir_ino=source_dir_ino,
    )
    collection.upsert(
        documents=[content],
        ids=[drawer_id],
        metadatas=[metadata],
    )
    return True


# =============================================================================
# PROCESS ONE FILE
# =============================================================================


def _prefetched_as_mined(source_file: str, mined_mtimes: Optional[dict]) -> bool:
    """True when the prefetched groups prove ``file_already_mined()`` would
    return True: a complete group's stored mtime matches the file's on-disk
    mtime within the same 1 ms tolerance. False means "ask the palace", never
    "not mined".
    """
    if not mined_mtimes:
        return False
    stored = mined_mtimes.get(source_file)
    if not stored:
        return False
    try:
        current_mtime = os.path.getmtime(source_file)
    except OSError:
        return False
    return any(abs(mtime - current_mtime) < 0.001 for mtime in stored)


def process_file(
    filepath: Path,
    project_path: Path,
    collection,
    wing: str,
    rooms: list,
    agent: str,
    dry_run: bool,
    closets_col=None,
    chunk_size: int = None,
    chunk_overlap: int = None,
    min_chunk_size: int = None,
    max_chunks_per_file: Optional[int] = None,
    mined_mtimes: Optional[dict] = None,
    aaak_col=None,
    palace_path: Optional[str] = None,
) -> tuple:
    """Read, chunk, route, and file one file.

    Returns ``(drawer_count, room_name, skip_reason)``. ``skip_reason`` is
    ``None`` on success and on every non-chunk-cap skip path: already
    filed (pre- or post-lock re-check) or unreadable (``OSError``). It is
    ``"too_short"`` when the stripped content is below ``min_chunk_size``,
    so the mine summary can name those files. It is ``"chunk_cap"``
    when the per-file chunk cap aborted the file. Callers use the tag to
    surface a separate counter in the mine summary. It is
    ``"purge_failed"`` when the stale-drawer purge raised: the new drawers
    stay marked unfinished, and the mine counts it as an error rather than a
    skip. A file whose drawer ids belong to another source is refused and
    counted the same way.

    ``mined_mtimes`` is :func:`prefetch_complete_mtimes`'s map for this
    mine. A file it proves already filed is skipped without querying the
    palace; any other file goes through ``file_already_mined()``.
    """
    effective_min = min_chunk_size if min_chunk_size is not None else MIN_CHUNK_SIZE

    # Skip if already filed
    source_file = str(filepath)
    if not dry_run and (
        _prefetched_as_mined(source_file, mined_mtimes)
        or file_already_mined(collection, source_file, check_mtime=True, owner="project")
    ):
        return 0, "general", None

    read_result = _read_text_no_follow(filepath, project_path)
    if read_result is None:
        return 0, "general", None
    content, read_mtime, source_encoding = read_result

    content = content.strip()
    if len(content) < effective_min:
        return 0, "general", "too_short"

    room = detect_room(filepath, content, rooms, project_path)
    chunks = chunk_text(
        content,
        source_file,
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        min_chunk_size=min_chunk_size,
    )

    effective_cap = _resolve_max_chunks_per_file(max_chunks_per_file)
    if effective_cap > 0 and len(chunks) > effective_cap:
        # Skip notice goes to stderr alongside the existing symlink-skip
        # warning style (see ``scan_project``'s ``SKIP: <rel> (symlink)``
        # line). This keeps ``mempalace mine ... > out.log 2> err.log``
        # piping coherent: degraded outcomes on stderr, progress on stdout.
        print(
            f"  ! [skip] {filepath.name[:50]:50} produced {len(chunks)} chunks "
            f"(> {effective_cap}); raise via --max-chunks-per-file or "
            f"MEMPALACE_MAX_CHUNKS_PER_FILE (set 0 to disable), or add to "
            f"SKIP_FILENAMES if this is a generated artifact",
            file=sys.stderr,
        )
        return 0, room, "chunk_cap"

    if dry_run:
        print(f"    [DRY RUN] {filepath.name} -> room:{room} ({len(chunks)} drawers)")
        return len(chunks), room, None

    # Lock this file so concurrent agents don't interleave their writes and
    # prunes. Without the lock, two agents can both pass file_already_mined()
    # and both file the file — creating duplicates or losing data.
    with mine_lock(source_file):
        # Re-check after acquiring lock — another agent may have just finished
        if file_already_mined(collection, source_file, check_mtime=True, owner="project"):
            return 0, room, None

        # source_mtime is the mtime paired with the content actually read
        # above (from _read_text_no_follow's own fstat), not a fresh re-stat
        # here -- see #22. Re-statting separately can observe a file that was
        # appended to between the read and this point, stamping drawers with
        # an mtime that doesn't match what was actually chunked; the next
        # mine's freshness check then sees stored-mtime == current-disk-mtime
        # and silently, permanently skips the appended tail.
        source_mtime = read_mtime

        # Which directory this file is being read from, taken as its inode
        # so ``sync`` can ask the same question later. Nothing is written to
        # the source tree for this. A directory that cannot be stat'ed answers
        # None and the drawers carry no identity, which is what every drawer
        # filed before this looked like.
        source_dir_ino = source_directory_identity(filepath)

        # Content date: extract once per file (not per chunk) and
        # share across all chunks. Reads filename / frontmatter / content /
        # mtime hierarchy. Returns None when nothing usable found → caller
        # falls back to filed_at downstream.
        file_content_date, file_content_date_source = _extract_content_date_with_source(
            source_file, content
        )

        drawers = [
            (
                make_drawer_id_from_chunk(wing, room, source_file, chunk["chunk_index"]),
                chunk["content"],
                _build_drawer_metadata(
                    wing,
                    room,
                    source_file,
                    chunk["chunk_index"],
                    agent,
                    chunk["content"],
                    source_mtime,
                    line_start=chunk.get("line_start"),
                    line_end=chunk.get("line_end"),
                    content_date=file_content_date,
                    content_date_source=file_content_date_source,
                    source_dir_ino=source_dir_ino,
                    source_encoding=source_encoding,
                ),
            )
            for chunk in chunks
        ]

        def rebuild_closets(drawers_added, drawers):
            # Build closet — the searchable index pointing to these drawers.
            # Purge unconditionally: the old drawers this closet pointed at are
            # gone, so a re-mine that ends up with zero filed drawers must still
            # end up with zero closets, not stale ones dangling on deleted drawer
            # IDs (see #24). Only the closet rebuild itself is conditional on
            # there being new drawers to point at. A re-file that changed nothing
            # keeps the closets it has, including LLM-generated ones.
            if closets_col:
                purge_file_closets(closets_col, source_file)
            if closets_col and drawers_added > 0:
                # Pass drawer_metas so build_closet_lines can emit the
                # 4-segment pointer (``topic|entities|YYYY-MM-DD:Lstart-Lend|→ids``)
                # when line_start / line_end / content_date are present. Falls
                # back to the legacy 3-segment form automatically when not.
                closet_lines = build_closet_lines(
                    source_file,
                    [drawer_id for drawer_id, _, _ in drawers],
                    content,
                    wing,
                    room,
                    drawer_metas=[meta for _, _, meta in drawers],
                )
                closet_id_base = (
                    f"closet_{wing}_{room}_{hashlib.sha256(source_file.encode()).hexdigest()[:24]}"
                )
                entities = _extract_entities_for_metadata(content)
                closet_meta = {
                    "wing": wing,
                    "room": room,
                    "source_file": source_file,
                    "drawer_count": int(drawers_added),
                    "filed_at": utc_now_iso(),
                    "normalize_version": NORMALIZE_VERSION,
                }
                if entities:
                    closet_meta["entities"] = entities
                upsert_closet_lines(closets_col, closet_id_base, closet_lines, closet_meta)

        # The project miner's own drawers for this path are replaced; a
        # conversation, diary or manual drawer filed under the same path stays.
        # A failed stale-drawer purge or an id collision is an error the mine
        # counts, not a skip, and does not stop the files after this one.
        try:
            drawers_added = write_file_drawers(
                collection,
                source_file,
                drawers,
                aaak_col=aaak_col,
                owner="project",
                palace_path=palace_path,
                before_complete=rebuild_closets,
            )
        except (StaleDrawerPurgeFailed, CollisionError) as exc:
            print(f"  ! [error] {filepath.name[:50]:50} {exc}", file=sys.stderr)
            return 0, room, "purge_failed"

    return drawers_added, room, None


# =============================================================================
# SCAN PROJECT
# =============================================================================


def scan_project(
    project_dir: str,
    respect_gitignore: bool = True,
    include_ignored: list = None,
    exclude_patterns: list = None,
    readable_extensions=None,
) -> list:
    """Return list of all readable file paths under ``project_dir``.

    Skips symlinks and oversized files. Each skipped symlink is logged to
    ``sys.stderr`` with a ``  SKIP: <relative-path> (symlink)`` line so the
    caller can tell why a directory looks empty after walking.

    ``readable_extensions`` overrides the built-in
    :data:`READABLE_EXTENSIONS` whitelist — pass the result of
    :func:`effective_readable_extensions` so the configured
    include/exclude layers apply. ``None`` keeps the built-in list.

    When ``respect_gitignore`` is set, both per-directory ``.gitignore``
    files AND the repository-level ``<project>/.git/info/exclude`` are
    honoured (see :func:`load_repo_exclude_matcher`). The repo-level file is
    anchored at the project root so its patterns prune the entire tree —
    this is what keeps a git-worktree that a user excluded locally from being
    double-mined as a duplicate wing (MemPalace/mempalace#2599).
    In addition to gitignore, known build/cache directories and Claude Code
    worktree locations (``.worktrees/``, ``.claude/worktrees/``) are always
    pruned via :func:`should_skip_dir`, independent of ``respect_gitignore``.
    """
    project_path = Path(project_dir).expanduser().resolve()
    effective_extensions = (
        readable_extensions if readable_extensions is not None else READABLE_EXTENSIONS
    )
    files = []
    active_matchers = []
    matcher_cache = {}
    include_paths = normalize_include_paths(include_ignored)
    exclude_matcher = GitignoreMatcher.from_patterns(project_path, exclude_patterns or [])

    # Honour the repo-level ``.git/info/exclude`` across the whole tree. It is
    # anchored at the project root, so it survives the per-directory pruning
    # of per-directory matchers below (those are dropped as we descend past
    # their directory, but the root matcher stays because the root is always
    # an ancestor). Only applies under gitignore, matching ``.gitignore``.
    if respect_gitignore:
        repo_exclude_matcher = load_repo_exclude_matcher(project_path, matcher_cache)
        if repo_exclude_matcher is not None:
            active_matchers.append(repo_exclude_matcher)

    for root, dirs, filenames in os.walk(project_path):
        root_path = Path(root)

        if respect_gitignore:
            active_matchers = [
                matcher
                for matcher in active_matchers
                if root_path == matcher.base_dir or matcher.base_dir in root_path.parents
            ]
            current_matcher = load_gitignore_matcher(root_path, matcher_cache)
            if current_matcher is not None:
                active_matchers.append(current_matcher)

        dirs[:] = [
            d
            for d in dirs
            if is_force_included(root_path / d, project_path, include_paths)
            or not should_skip_dir(root_path / d)
        ]
        if respect_gitignore and active_matchers:
            dirs[:] = [
                d
                for d in dirs
                if is_force_included(root_path / d, project_path, include_paths)
                or not is_gitignored(root_path / d, active_matchers, is_dir=True)
            ]
        if exclude_matcher:
            dirs[:] = [
                d
                for d in dirs
                if is_force_included(root_path / d, project_path, include_paths)
                or exclude_matcher.matches(root_path / d, is_dir=True) is not True
            ]

        for filename in filenames:
            filepath = root_path / filename
            force_include = is_force_included(filepath, project_path, include_paths)
            exact_force_include = is_exact_force_include(filepath, project_path, include_paths)

            if not force_include and filename in SKIP_FILENAMES:
                continue
            if filepath.suffix.lower() not in effective_extensions and not exact_force_include:
                continue
            if respect_gitignore and active_matchers and not force_include:
                if is_gitignored(filepath, active_matchers, is_dir=False):
                    continue
            # Skip files matching project-level exclude_patterns (mempalace.yaml).
            # force_include paths bypass this check so callers can selectively
            # re-include files that would otherwise be excluded.
            if (
                not force_include
                and exclude_matcher
                and exclude_matcher.matches(filepath, is_dir=False)
            ):
                continue
            # Skip symlinks — prevents following links to /dev/urandom, etc.
            if filepath.is_symlink():
                rel = filepath.relative_to(project_path).as_posix()
                try:
                    print(f"  SKIP: {rel} (symlink)", file=sys.stderr)
                except OSError:
                    pass
                continue
            # Skip files exceeding size limit, or those whose stat() raises
            # (permission denied, racing delete, broken symlink that survived
            # the earlier is_symlink check). Both branches log to stderr to
            # match the SKIP: (symlink) line above, so no file is dropped
            # here without a word.
            try:
                file_stat = filepath.stat()
                # Reject anything that is not a regular file before it can
                # reach a reader. os.walk lists FIFOs, sockets and device
                # nodes as plain filenames and the extension filter above
                # decides by name, so ``notes.md`` can be a named pipe.
                # stat() itself never blocks on one; opening it can.
                if not stat.S_ISREG(file_stat.st_mode):
                    print(
                        f"  SKIP: {filepath.name} (not a regular file)",
                        file=sys.stderr,
                    )
                    continue
                file_size = file_stat.st_size
                if file_size > MAX_FILE_SIZE:
                    print(
                        f"  SKIP: {filepath.name} ({file_size / (1024 * 1024):.1f} MB)"
                        f" exceeds {MAX_FILE_SIZE // (1024 * 1024)} MB limit",
                        file=sys.stderr,
                    )
                    continue
            except OSError as exc:
                # Prefer ``exc.strerror`` so the path isn't duplicated in the
                # output (PermissionError stringifies to
                # ``[Errno 13] Permission denied: '<path>'`` and the path is
                # already in the SKIP prefix). Falls back to the default repr
                # when strerror is unset.
                print(
                    f"  SKIP: {filepath.name} (stat error: {exc.strerror or exc})",
                    file=sys.stderr,
                )
                continue
            files.append(filepath)
    return files


# =============================================================================
# The project mine
# =============================================================================


_TOO_SHORT_NAMES_SHOWN = 10


def _note_too_short(too_short: list, skip_reason, filepath: Path) -> None:
    """Keep the name of a file skipped as too short for the mine summary."""
    if skip_reason == "too_short":
        too_short.append(filepath.name)


def _print_skip_summary(dry_run: bool, skipped: int, too_short: list, min_chars: int) -> None:
    """Mine-summary lines for files skipped other than by the chunk cap.

    The residual bucket label depends on mode: dry-run bypasses the
    already-mined check, so the only paths producing (0, room, None) under
    dry_run are OSError / post-lock re-check (and re-check itself is
    unreachable when nothing is being written). Outside dry_run, the
    dominant case is "already filed". Too-short files get their own line,
    with their names and the minimum size, so a user can see why a small
    file produced no drawers.
    """
    residual_label = (
        "Files skipped (read error)" if dry_run else "Files skipped (already filed or other)"
    )
    print(f"  {residual_label}: {max(0, skipped - len(too_short))}")
    if not too_short:
        return
    print(
        f"  Files skipped (under {min_chars} chars, the minimum to file): {len(too_short)} "
        "(set min_chunk_size in config.json to change it)"
    )
    for name in too_short[:_TOO_SHORT_NAMES_SHOWN]:
        print(f"    - {name}")
    if len(too_short) > _TOO_SHORT_NAMES_SHOWN:
        print(f"    ... and {len(too_short) - _TOO_SHORT_NAMES_SHOWN} more")


def mine(
    project_dir: str,
    palace_path: str,
    wing_override: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    respect_gitignore: bool = True,
    include_ignored: list = None,
    files: list = None,
    max_chunks_per_file: Optional[int] = None,
    include_extensions: list = None,
    exclude_extensions: list = None,
):
    """Mine a project directory into the palace.

    ``files`` may optionally be a pre-scanned list of file paths from
    :func:`scan_project`. When provided, the corpus walk is skipped — the
    caller (e.g. ``init`` showing a file-count estimate before the mine
    prompt) avoids walking the tree twice. When ``None`` (the default),
    ``mine`` walks the tree itself just like before. A pre-scanned list
    is still filtered against the effective extension whitelist, minus
    exact force-included paths.

    ``max_chunks_per_file`` overrides the per-file chunk cap (see
    :func:`_resolve_max_chunks_per_file`). ``None`` defers to
    ``MEMPALACE_MAX_CHUNKS_PER_FILE`` or ``MAX_CHUNKS_PER_FILE``; ``0``
    disables the cap entirely.

    ``include_extensions`` / ``exclude_extensions`` are the most specific
    layer of the configurable extension whitelist (CLI flags
    ``--include-extension`` / ``--exclude-extension``); the project
    ``mempalace.yaml`` and machine-wide ``config.json`` keys of the same
    names sit below them. See
    :func:`resolve_readable_extensions` for the precedence rules.
    """
    mine_kwargs = {
        "include_extensions": include_extensions,
        "exclude_extensions": exclude_extensions,
    }
    try:
        if dry_run:
            return _mine_impl(
                project_dir,
                palace_path,
                wing_override=wing_override,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                respect_gitignore=respect_gitignore,
                include_ignored=include_ignored,
                files=files,
                max_chunks_per_file=max_chunks_per_file,
                **mine_kwargs,
            )

        # MineAlreadyRunning propagates so the CLI can render a clear holder-aware
        # message and exit non-zero. In-process callers (tests, library users) that
        # expect to coexist with another writer should handle the exception.
        with mine_palace_lock(palace_path):
            return _mine_impl(
                project_dir,
                palace_path,
                wing_override=wing_override,
                agent=agent,
                limit=limit,
                dry_run=dry_run,
                respect_gitignore=respect_gitignore,
                include_ignored=include_ignored,
                files=files,
                max_chunks_per_file=max_chunks_per_file,
                **mine_kwargs,
            )
    finally:
        _cleanup_mine_pid_file()


def _project_wing(raw, project_path: Path) -> str:
    """The wing a project config names, safe to store on drawers and print.

    The config can arrive with a cloned repository. A valid name is kept as
    written. A rejected one becomes the one wing slug, and with nothing usable
    the project falls back to the wing it has without a config. Drawers already
    filed under the old spelling stay there. ``wing_aliases`` links the two by
    slug, so a name with no slug (``+++``) stays reachable only by that name or an
    unfiltered search. Only scalars are turned into text, because yaml aliases can
    build a small value whose text form is exponentially large.
    """
    from .config import normalize_wing_name, sanitize_name

    try:
        return sanitize_name(raw, "wing")
    except ValueError:
        pass
    text = str(raw) if isinstance(raw, (str, int, float)) else ""
    wing = normalize_wing_name(text) or normalize_wing_name(project_path.name) or "project"
    shown = ascii(text[:80]) if text else f"of type {type(raw).__name__}"
    print(f"  Invalid wing {shown} in project config: using {ascii(wing)}.", file=sys.stderr)
    return wing


def _compute_hallways_after_mine(wing, collection, graph_config) -> None:
    """Recompute the mined wing's hallways, capped by wing size.

    Within-wing hallways link entities (people, projects, concepts) that
    co-occur in drawers across this wing's rooms. Mirrors the tunnel-compute
    fault-tolerance pattern — hallway computation must never fail a mine;
    it's a derived analytic, not load-bearing for the drawer write that
    already committed. A wing over ``hallway_auto_max_wing_drawers`` gets one
    line on stdout, with the rest of the mine's output, naming the wing, the
    setting and the rebuild command, so its hallways never go stale silently.
    """
    try:
        hallways_created = compute_hallways_for_wing(
            wing,
            col=collection,
            config=graph_config,
            max_wing_drawers=graph_config.hallway_auto_max_wing_drawers,
        )
        if hallways_created:
            print(f"\n  Hallways: +{len(hallways_created)} within-wing entity link(s)")
    except WingTooLargeForHallways as e:
        # stdout, not stderr: the MCP mine tool and a mine forwarded to the
        # hub return only the mine's stdout, and this line is how the caller
        # learns the wing's hallways were left as they were.
        print(f"\n  {e}")
    except Exception as e:
        print(
            f"\n  WARNING: hallway computation skipped — {e}",
            file=sys.stderr,
        )


def _mine_corpus_files(
    project_dir: str,
    project_path: Path,
    config: dict,
    files: Optional[list],
    respect_gitignore: bool,
    include_ignored: list,
    include_extensions: list,
    exclude_extensions: list,
) -> tuple:
    """Resolve the effective extension whitelist and the file list to mine.

    Returns ``(files, extension_additions, extension_removals)`` — the
    additions/removals are the deltas from :data:`READABLE_EXTENSIONS`
    that the mine header prints as its ``Ext:`` line. ``files`` is a
    pre-scanned list when the caller provided one, else a fresh scan.

    A pre-scanned list may come from a scan that used different extension
    layers; it is re-filtered against the effective whitelist so the mine
    never files what the configuration excludes. Exact force-included
    paths keep bypassing it, exactly as in scan_project.
    """
    effective_extensions = effective_readable_extensions(
        project_dir,
        cli_include=include_extensions,
        cli_exclude=exclude_extensions,
        project_config=config,
    )
    extension_additions = sorted(effective_extensions - READABLE_EXTENSIONS)
    extension_removals = sorted(READABLE_EXTENSIONS - effective_extensions)

    if files is None:
        files = scan_project(
            project_dir,
            respect_gitignore=respect_gitignore,
            include_ignored=include_ignored,
            exclude_patterns=config.get("exclude_patterns", []),
            readable_extensions=effective_extensions,
        )
        return files, extension_additions, extension_removals

    files = _filter_prescanned_by_extensions(
        files, effective_extensions, project_path, include_ignored
    )
    exclude_patterns = config.get("exclude_patterns", [])
    if exclude_patterns:
        files = _apply_exclude_patterns_to_prescanned_files(
            files, project_path, exclude_patterns, include_ignored
        )
    return files, extension_additions, extension_removals


def _print_mine_header(
    wing,
    rooms,
    files,
    limit,
    extension_additions,
    extension_removals,
    palace_path,
    dry_run,
    respect_gitignore,
    include_ignored,
):
    """Print the mine banner. The device line is resolved here, before the
    banner, so an explicit device torch cannot use warns above the header
    rather than inside it."""
    from .embedding import describe_device

    device = describe_device()
    print(f"\n{'=' * 55}")
    print("  MemPalace Mine")
    print(f"{'=' * 55}")
    print(f"  Wing:    {wing}")
    print(f"  Rooms:   {', '.join(r['name'] for r in rooms)}")
    limit_suffix = f" (limit: {limit} new)" if limit > 0 else ""
    print(f"  Files:   {len(files)}{limit_suffix}")
    if extension_additions or extension_removals:
        ext_parts = []
        if extension_additions:
            ext_parts.append("+" + ",".join(extension_additions))
        if extension_removals:
            ext_parts.append("-" + ",".join(extension_removals))
        print(f"  Ext:     {'  '.join(ext_parts)}")
    print(f"  Palace:  {palace_path}")
    print(f"  Device:  {device}")
    if dry_run:
        print("  DRY RUN -- nothing will be filed")
    if not respect_gitignore:
        print("  .gitignore: DISABLED")
    if include_ignored:
        print(f"  Include: {', '.join(sorted(normalize_include_paths(include_ignored)))}")
    print(f"{'-' * 55}\n")


def _mine_impl(
    project_dir: str,
    palace_path: str,
    wing_override: str = None,
    agent: str = "mempalace",
    limit: int = 0,
    dry_run: bool = False,
    respect_gitignore: bool = True,
    include_ignored: list = None,
    files: list = None,
    max_chunks_per_file: Optional[int] = None,
    include_extensions: list = None,
    exclude_extensions: list = None,
):
    from .config import MempalaceConfig

    writes_at_start = palace_write_serial()
    project_path = Path(project_dir).expanduser().resolve()
    config = load_config(project_dir)
    palace_config = MempalaceConfig()

    cfg_chunk_size = palace_config.chunk_size
    cfg_chunk_overlap = palace_config.chunk_overlap
    cfg_min_chunk_size = palace_config.min_chunk_size

    wing = wing_override or _project_wing(config.get("wing"), project_path)
    rooms = config.get("rooms", [{"name": "general", "description": "All project files"}])

    files, extension_additions, extension_removals = _mine_corpus_files(
        project_dir,
        project_path,
        config,
        files,
        respect_gitignore=respect_gitignore,
        include_ignored=include_ignored,
        include_extensions=include_extensions,
        exclude_extensions=exclude_extensions,
    )

    # Resolved before the header: an explicit device torch cannot use warns
    # here, so the warning is printed above the header, not inside it.
    _print_mine_header(
        wing=wing,
        rooms=rooms,
        files=files,
        limit=limit,
        extension_additions=extension_additions,
        extension_removals=extension_removals,
        palace_path=palace_path,
        dry_run=dry_run,
        respect_gitignore=respect_gitignore,
        include_ignored=include_ignored,
    )

    if not dry_run:
        collection = get_collection(palace_path)
        closets_col = get_closets_collection(palace_path)
        aaak_col = open_aaak_collection(palace_path)
        # One sqlite pass instead of one get(where=source_file) per file,
        # which costs ~0.1 s each on a 1M-drawer palace. None on
        # other backends: every file then takes the per-file check.
        mined_mtimes = prefetch_complete_mtimes(collection, [str(f) for f in files])
    else:
        collection = None
        closets_col = None
        aaak_col = None
        mined_mtimes = None

    total_drawers = 0
    files_mined = 0
    files_skipped = 0
    files_skipped_chunk_cap = 0
    files_too_short: list = []
    files_failed: list = []
    files_processed = 0
    last_file = None
    room_counts = defaultdict(int)
    effective_chunk_cap = _resolve_max_chunks_per_file(max_chunks_per_file)

    try:
        for i, filepath in enumerate(files, 1):
            collection, closets_col = _yield_and_reopen(palace_path, collection, closets_col)
            try:
                drawers, room, skip_reason = process_file(
                    filepath=filepath,
                    project_path=project_path,
                    collection=collection,
                    wing=wing,
                    rooms=rooms,
                    agent=agent,
                    dry_run=dry_run,
                    closets_col=closets_col,
                    aaak_col=aaak_col,
                    palace_path=palace_path,
                    chunk_size=cfg_chunk_size,
                    chunk_overlap=cfg_chunk_overlap,
                    min_chunk_size=cfg_min_chunk_size,
                    # Pass the already-resolved int so ``process_file``'s
                    # ``override is not None`` branch skips the env re-read;
                    # otherwise a malformed env var would emit its warning
                    # per file.
                    max_chunks_per_file=effective_chunk_cap,
                    mined_mtimes=mined_mtimes,
                )
            except KeyboardInterrupt:
                # Re-raise so the outer handler prints the summary; we
                # capture the last-attempted file via last_file below.
                last_file = filepath.name
                raise
            files_processed = i
            last_file = filepath.name
            # All zero-drawer outcomes increment ``files_skipped`` in both
            # modes so the summary "Files processed" arithmetic and the
            # residual-skip counter stay honest under ``--dry-run`` too. The
            # chunk-cap counter is partitioned out for its dedicated
            # summary line. A file
            # that failed is neither skipped nor mined.
            if skip_reason == "purge_failed":
                files_failed.append(str(filepath))
            elif drawers == 0:
                files_skipped += 1
                if skip_reason == "chunk_cap":
                    files_skipped_chunk_cap += 1
                _note_too_short(files_too_short, skip_reason, filepath)
            else:
                total_drawers += drawers
                room_counts[room] += 1
                files_mined += 1
                if not dry_run:
                    print(f"  + [{i:4}/{len(files)}] {filepath.name[:50]:50} +{drawers}")
                if limit > 0 and files_mined >= limit:
                    break

        if not dry_run:
            from .config import MempalaceConfig

            graph_config = MempalaceConfig(palace_path=palace_path)
            # Cross-wing topic tunnels: after every file in this wing has been
            # processed, link this wing to any other wing that shares a
            # confirmed TOPIC label. Out of scope for v1: manifest-dependency
            # overlap, per-topic allow/deny lists, search-result surfacing.
            try:
                tunnels_added = _compute_topic_tunnels_for_wing(wing, config=graph_config)
                if tunnels_added:
                    print(f"\n  Topic tunnels: +{tunnels_added} cross-wing link(s)")
            except Exception as e:
                # Tunnel computation must never fail a mine — degrade quietly.
                print(
                    f"\n  WARNING: topic tunnel computation skipped — {e}",
                    file=sys.stderr,
                )

            _compute_hallways_after_mine(wing, collection, graph_config)

            # Cross-wing entity tunnels: derived from the hallway records
            # materialized just above. When an entity appears in hallways of
            # this wing AND another wing, a tunnel bridges them. Runs in
            # parallel with topic tunnels — both kinds coexist via
            # ``kind="entity"`` / ``kind="topic"``. Same fault-tolerance
            # pattern: never fail a mine over a derived analytic.
            try:
                entity_tunnels_added = _compute_entity_tunnels_for_wing(wing, config=graph_config)
                if entity_tunnels_added:
                    print(f"\n  Entity tunnels: +{entity_tunnels_added} cross-wing entity link(s)")
            except Exception as e:
                print(
                    f"\n  WARNING: entity tunnel computation skipped — {e}",
                    file=sys.stderr,
                )

            _validate_palace_fts5_after_mine(palace_path, writes_since=writes_at_start)

        print(f"\n{'=' * 55}")
        print("  Done.")
        print(f"  Files processed: {files_processed - files_skipped - len(files_failed)}")
        print_files_failed(files_failed)
        _print_skip_summary(
            dry_run,
            files_skipped - files_skipped_chunk_cap,
            files_too_short,
            cfg_min_chunk_size,
        )
        if files_skipped_chunk_cap > 0:
            # ``effective_chunk_cap`` is necessarily > 0 here: ``process_file``
            # only emits the ``"chunk_cap"`` skip_reason when its own
            # ``effective_cap > 0`` guard passes (see ``process_file``).
            print(
                f"  Files skipped (chunk cap {effective_chunk_cap}): {files_skipped_chunk_cap} "
                f"(raise via --max-chunks-per-file or MEMPALACE_MAX_CHUNKS_PER_FILE; "
                f"set 0 to disable)"
            )
        print(f"  Drawers filed: {total_drawers}")
        _print_room_counts(room_counts)
        print('\n  Next: mempalace search "what you\'re looking for"')
        print(f"{'=' * 55}\n")
    except KeyboardInterrupt:
        # Idempotent re-mine: deterministic drawer IDs mean already-filed
        # drawers upsert to the same row on next run, so partial progress
        # is safe to leave in place. A second Ctrl-C during this print
        # propagates to the default handler — we don't try to catch
        # everything.
        print("\n\n  Mine interrupted.")
        print(f"    files_processed: {files_processed}/{len(files)}")
        print(f"    drawers_filed:   {total_drawers}")
        print(f"    last_file:       {last_file or '<none>'}")
        print(
            f"\n  Re-run `mempalace mine {shlex.quote(project_dir)}` to resume — "
            "already-filed drawers are\n  upserted idempotently and will not duplicate.\n"
        )
        sys.exit(130)
    except MineValidationError:
        # End-of-mine FTS5 validation failed. The loop completed
        # successfully; cmd_mine prints the recovery banner. Don't print a
        # "Mine aborted" partial-progress summary here: the mine didn't
        # abort mid-loop, the post-write integrity check did, and the
        # double-banner would mislead the operator.
        raise
    except Exception as exc:
        # Without this, an arbitrary exception (ONNX bad_alloc, chromadb HNSW
        # error, OS fault) propagates and the process exits with no completion
        # banner — the operator sees only the final progress line and assumes
        # the mine succeeded. Print the partial-progress summary the
        # way we do for KeyboardInterrupt, then re-raise so the original
        # traceback still surfaces and the exit code is non-zero.
        print("\n\n  Mine aborted by exception.")
        print(f"    files_processed: {files_processed}/{len(files)}")
        print(f"    drawers_filed:   {total_drawers}")
        print(f"    last_file:       {last_file or '<none>'}")
        print(f"    error:           {type(exc).__name__}: {exc}")
        print(
            f"\n  Re-run `mempalace mine {shlex.quote(project_dir)}` after addressing "
            "the cause — already-filed\n  drawers are upserted idempotently and will "
            "not duplicate.\n"
        )
        raise
    finally:
        # Clean up the hooks-side PID lock if it points at us. A stale
        # entry already fails _pid_alive(), but actively removing the
        # file makes the state observable
        # (callers can stat it) and avoids accidental PID reuse on
        # short-lived test runs. Only remove if the file claims our
        # own PID — never another process's.
        _cleanup_mine_pid_file()

    # After the summary, so the operator still sees what was filed.
    raise_if_files_failed(files_failed, files_processed)


def _print_room_counts(room_counts) -> None:
    print("\n  By room:")
    for room, count in sorted(room_counts.items(), key=lambda x: x[1], reverse=True):
        print(f"    {room:20} {count} files")


def _yield_and_reopen(palace_path, collection, closets_col):
    """Pass a file boundary, reopening the collections if requests ran in it.

    A request in the hub's handoff may close the backend under these handles
    (a search resets the Chroma caches after a transient index error).
    Reopening returns the cached collection when nothing closed it. A dry run
    holds no collections and gets ``None`` back.
    """
    if not mine_yield_point() or collection is None:
        return collection, closets_col
    return get_collection(palace_path), get_closets_collection(palace_path)


def _cleanup_mine_pid_file() -> None:
    """Remove this process's per-target PID slot on exit.

    Hook-spawned mines receive ``MEMPALACE_MINE_PID_FILE`` in their env
    pointing at the slot the hook claimed for them
    (``~/.mempalace/hook_state/mine_pids/mine_<sha>.pid``). When the
    subprocess exits — cleanly, on error, or via Ctrl-C — it removes its
    own slot so the next hook fire isn't briefly fooled by a stale PID
    before ``_pid_alive`` returns False.

    Only delete the slot if it claims our own PID; any other PID is left
    alone (it could belong to an unrelated mine that just claimed the
    same slot via a stale-reclaim race).
    """
    pid_file_env = os.environ.get("MEMPALACE_MINE_PID_FILE", "")
    if not pid_file_env:
        return
    try:
        pid_file = Path(pid_file_env)
        if not pid_file.exists():
            return
        recorded = pid_file.read_text().strip()
        # PID file format: "{pid} {unix_timestamp}" (the timestamp drives
        # stale-by-age detection).  Old-format files (bare
        # "{pid}") are also handled: split on whitespace and take the
        # first token as the PID.
        pid_token = recorded.split()[0] if recorded else ""
        if pid_token and pid_token.isdigit() and int(pid_token) == os.getpid():
            pid_file.unlink()
    except OSError:
        # Best-effort cleanup; never fail the mine over PID bookkeeping.
        pass


_HOOK_MINE_EXIT_GRACE_SECONDS = 60.0
_HOOK_MINE_EXIT_GRACE_ENV = "MEMPALACE_HOOK_MINE_EXIT_GRACE_SECONDS"
_ACTIVE_EXIT_WATCHDOG = None


class _HookMineExitWatchdog:
    """Handle for an independent process waiting on interpreter shutdown."""

    def __init__(self, process) -> None:
        self.process = process
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            # Unbuffered, one-byte pipe write: no stdout/stderr locks or flush.
            os.write(self.process.stdin.fileno(), b"S")
        except (OSError, ValueError):
            pass

    def cancel(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            self.process.wait(timeout=5)
        self.process.stdin.close()


def _hook_mine_exit_grace_seconds() -> float:
    import math

    raw = os.environ.get(_HOOK_MINE_EXIT_GRACE_ENV, "").strip()
    if raw:
        try:
            value = float(raw)
            if math.isfinite(value) and value > 0:
                return value
        except ValueError:
            pass
    return float(_HOOK_MINE_EXIT_GRACE_SECONDS)


def _arm_hook_mine_exit_watchdog(exit_code: int = 0) -> Optional[_HookMineExitWatchdog]:
    """Bound hook-mine shutdown with supervision outside this interpreter.

    The helper starts its grace period at interpreter shutdown, before Python
    joins worker threads. It survives native finalization and never writes or
    flushes diagnostic streams. Windows preserves ``exit_code`` on forced
    termination; POSIX reports SIGKILL (a nonzero failure status).

    Manual mines without ``MEMPALACE_MINE_PID_FILE`` remain unaffected.
    """
    global _ACTIVE_EXIT_WATCHDOG

    if not os.environ.get("MEMPALACE_MINE_PID_FILE"):
        return None

    _cleanup_mine_pid_file()

    if _ACTIVE_EXIT_WATCHDOG is not None:
        _ACTIVE_EXIT_WATCHDOG.cancel()

    import atexit
    import threading

    from ._mine_exit_watchdog import start_watchdog

    code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else 1
    handle = _HookMineExitWatchdog(start_watchdog(_hook_mine_exit_grace_seconds(), code))
    register_threading_atexit = getattr(threading, "_register_atexit", None)
    if callable(register_threading_atexit):
        try:
            register_threading_atexit(handle.start)
        except RuntimeError:
            handle.start()
    atexit.register(handle.start)
    _ACTIVE_EXIT_WATCHDOG = handle
    return handle


def _compute_topic_tunnels_for_wing(wing: str, config=None) -> int:
    """Drop tunnels between ``wing`` and every other wing that shares
    confirmed topics, honoring the ``topic_tunnel_min_count`` config knob.

    Returns the number of tunnels created or refreshed. Zero means no
    overlap found (or the registry has no ``topics_by_wing`` map yet).
    """
    from .config import MempalaceConfig
    from .palace_graph import topic_tunnels_for_wing

    topics_map = get_topics_by_wing()
    if not topics_map or wing not in topics_map:
        return 0
    cfg = config or MempalaceConfig()
    min_count = cfg.topic_tunnel_min_count
    created = topic_tunnels_for_wing(wing, topics_map, min_count=min_count, config=cfg)
    return len(created)


def _compute_entity_tunnels_for_wing(wing: str, config=None) -> int:
    """Drop tunnels between ``wing`` and every other wing that shares an
    entity via the within-wing hallway primitive.

    Reads each entity's strongest hallway per wing
    (``mempalace.hallways.entity_strength_records``) and materializes
    cross-wing tunnels for any entity that has hallways in this wing AND at
    least one other wing. Tunnels use ``kind="entity"``
    and the synthetic endpoint room ``entity:<name>`` so they're
    distinguishable from explicit and topic tunnels at read time but
    interchangeable with them via the standard ``list_tunnels`` /
    ``follow_tunnels`` API.

    Returns the number of tunnels created or refreshed. Zero means no
    eligible entity exists in this wing yet (or no hallway records do).
    """
    from .hallways import entity_strength_records
    from .palace_graph import entity_tunnels_for_wing

    # Not every hallway of the palace: the tunnels read one strength per
    # (wing, entity), so the store hands over only that.
    hallways = entity_strength_records(config=config)
    if not hallways:
        return 0
    created = entity_tunnels_for_wing(wing, hallways, config=config)
    return len(created)


# =============================================================================
# STATUS
# =============================================================================


def status(palace_path: str):
    """Show what's been filed in the palace.

    Tallies drawers by wing/room directly from ``chroma.sqlite3`` so a routine
    status check never cold-loads the HNSW vector index — a load that costs
    tens of seconds of CPU per call on large palaces. Falls back to the
    ChromaDB client path when the sqlite read is unavailable (missing DB,
    un-bootstrapped collection, or an unexpected schema); the fallback also
    emits the state-specific guidance for absent/empty palaces.
    """
    from .backends.chroma import hnsw_capacity_status
    from .backends.chroma_sqlite import _sqlite_wing_room_counts

    counts = _sqlite_wing_room_counts(palace_path, "mempalace_drawers")
    if counts is not None:
        total, wing_rooms = counts
        _print_status(total, wing_rooms)
        return

    col = _open_collection_or_explain(palace_path)
    if col is None:
        return

    # Preflight HNSW divergence before falling back to the ChromaDB client
    # path: count() on a diverged segment can hit a native SIGSEGV/panic
    # class, which a try/except around count() cannot catch. This fallback
    # only runs when the direct sqlite read above was unavailable, so it's
    # the one place in this function that still touches count() directly.
    capacity_info = hnsw_capacity_status(palace_path, "mempalace_drawers")
    if capacity_info.get("diverged"):
        print(f"\n  HNSW index is diverged: {capacity_info.get('message', '')}")
        print("  Run `mempalace repair --mode from-sqlite --archive-existing` first.")
        return

    # Fast path: single-pass metadata fetch for backends that expose
    # get_all_metadata(). Avoids the O(n^2) offset loop below.
    get_all = getattr(col, "get_all_metadata", None)
    if callable(get_all):
        metas = [m or {} for m in get_all() if not is_bookkeeping(m)]
        wing_rooms: dict = defaultdict(lambda: defaultdict(int))
        for m in metas:
            wing_rooms[m.get("wing", "?")][m.get("room", "?")] += 1
        _print_status(len(metas), wing_rooms)
        return

    # Count by wing and room — paginate to avoid SQLite "too many SQL
    # variables" error on large palaces.
    total = col.count()
    bookkeeping = 0
    wing_rooms: dict = defaultdict(lambda: defaultdict(int))
    batch_size = 5000
    offset = 0
    while offset < total:
        r = col.get(limit=batch_size, offset=offset, include=["metadatas"])
        batch = r["metadatas"]
        if not batch:
            break
        for m in batch:
            if is_bookkeeping(m):
                bookkeeping += 1
                continue
            m = m or {}
            wing_rooms[m.get("wing", "?")][m.get("room", "?")] += 1
        offset += len(batch)

    _print_status(total - bookkeeping, wing_rooms)


def _describe_device_or_none() -> Optional[str]:
    """The embedding device label for status output, or None if it cannot be resolved."""
    from .embedding import describe_device

    try:
        return describe_device()
    except Exception:
        return None


def _print_status(total: int, wing_rooms: dict[str, dict[str, int]]) -> None:
    """Render the wing/room histogram shared by both status code paths."""
    print(f"\n{'=' * 55}")
    print(f"  MemPalace Status -- {total} drawers")
    device = _describe_device_or_none()
    if device:
        print(f"  Device:  {device}")
    print(f"{'=' * 55}\n")
    for wing, rooms in sorted(wing_rooms.items()):
        print(f"  WING: {wing}")
        for room, count in sorted(rooms.items(), key=lambda x: x[1], reverse=True):
            print(f"    ROOM: {room:20} {count:5} drawers")
        print()
    print(f"{'=' * 55}\n")
