"""
mempalace.palace — Shared palace operations.

Collection access, closets, mine locks, and mined-set checks used by both
miners and the MCP server. Public import path is ``mempalace.palace``.
"""

# The public import path remains ``mempalace.palace``. Implementation is
# split across this package so PRs can target collection access, closets,
# mine locks, or mined-set checks without colliding. Fragments exec into
# this package's globals (the same namespace as the historical module).

import contextlib
import hashlib
import logging
import os
import re
import sqlite3
import stat
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional, Union

from .. import paths
from .._source_state import source_fingerprint
from ..backends import (
    BackendClosedError,
    BackendError,
    BackendMismatchError,
    CollectionNotInitializedError,
    PalaceNotFoundError,
    PalaceRef,
    detect_backend_for_path,
    detect_backends_for_path,
    get_backend,
    get_backend_class,
    resolve_backend_for_palace,
)
from ..backends.embedding_wrapper import EmbeddingCollection
from ..collision_scan import CollisionError, assert_no_collisions
from ..entity_detector import (
    _apply_known_systems_prepass,
    _collapse_long_ascii_runs,
    _entity_blocklist,
    _get_coca_filter,
    _use_english_filters,
)
from ..metadata_types import coerce_metadata_types
from ..normalize import DEFAULT_TOOL_OUTPUT

logger = logging.getLogger(__name__)

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".next",
    "coverage",
    paths.DIRNAME,
    ".ruff_cache",
    ".mypy_cache",
    ".pytest_cache",
    ".cache",
    ".tox",
    ".nox",
    ".idea",
    ".vscode",
    ".ipynb_checkpoints",
    ".eggs",
    "htmlcov",
    "target",
    ".worktrees",
}

_DEFAULT_BACKEND = get_backend("chroma")
_EXPLICIT_BACKEND_ENV = "MEMPALACE_BACKEND_EXPLICIT"

# Schema version for drawer normalization. Bump when the normalization
# pipeline changes in a way that existing drawers should be rebuilt to pick up
# (e.g., new noise-stripping rules). `file_already_mined` treats drawers with
# a missing or stale `normalize_version` as "not mined", so the next mine pass
# silently rebuilds them — users don't need to manually erase + re-mine.
#
# v2 (2026-04): introduced strip_noise() for Claude Code JSONL; previous
#               drawers stored system tags / hook chrome verbatim.
# v3 (2026-10): user turns are no longer spell-corrected by default, ChatGPT
#               exports follow the active branch, lossy parsing steps are
#               stamped in ``transforms``, a conversation is filed under every
#               file that holds it, and non-UTF-8 sources decode losslessly.
#               Text that comes out the same keeps its stored embedding, so
#               the re-mine embeds only what changed.
NORMALIZE_VERSION = 3

# Revision of the conversation exchange chunker (``convo_miner.chunk_exchanges``),
# stamped on exchange-mode convo rows as ``convo_chunker_version``. The
# mined-set checks treat an older (or missing) revision the way they treat a
# stale ``normalize_version``, but only for exchange-mode rows — bumping
# NORMALIZE_VERSION instead would re-mine every project file too.
#
# v2 (2026-09): the chunker stopped discarding text (anything after a ``---``
#               line in a response, text before the first user turn, and units
#               at or below the min chunk size) and splits oversized units at
#               whitespace instead of mid-word.
CONVO_CHUNKER_VERSION = 2

# Revision of ``general_extractor.extract_memories``, stamped on general-mode
# convo rows as ``general_extractor_version`` under the same rule.
#
# v2 (2026-10): paragraphs that match no marker, or are under 20 characters,
#               are kept as ``general`` instead of dropped.
GENERAL_EXTRACTOR_VERSION = 2

# Per-mode chunker stamp: extract_mode -> (metadata key, current revision).
CHUNKER_VERSIONS = {
    "exchange": ("convo_chunker_version", CONVO_CHUNKER_VERSION),
    "general": ("general_extractor_version", GENERAL_EXTRACTOR_VERSION),
}

# The convo miner's ``tool_output`` setting (``normalize.TOOL_OUTPUT_MODES``)
# for the drawers it filed. Stamped only when it is not the default, so
# drawers filed under the default carry no new key; a missing key reads as
# the default. The mined-set checks treat a row filed under a different
# setting as not mined, so switching the setting re-mines each transcript
# once instead of skipping it as unchanged.
CONVO_TOOL_OUTPUT_KEY = "convo_tool_output"


def tool_output_metadata(tool_output: Optional[str]) -> dict:
    """The drawer metadata that records ``tool_output``: empty for the default."""
    if tool_output is None or tool_output == DEFAULT_TOOL_OUTPUT:
        return {}
    return {CONVO_TOOL_OUTPUT_KEY: tool_output}


# (palace_id, collection_name, model_name) tuples already validated this
# process, so the identity check (one metadata read) runs at most once per
# collection per run — keeps the hot get_collection path cheap.
_VALIDATED_IDENTITY: set = set()

_FRAGMENT_DIR = Path(__file__).resolve().parent
# Load order is a dependency sequence, not a catalog: later files use names
# defined earlier (collection before backend, locks before mined-set).
# Do not reorder this tuple.
_FRAGMENTS = (
    "collection.py",
    "backend.py",
    "closets.py",
    "mine_lock.py",
    "palace_lock.py",
    "mined.py",
    "writes.py",
)


def _exec_fragment(filename: str) -> None:
    from .._fragments import fragment_code

    exec(fragment_code(__name__, _FRAGMENT_DIR / filename), globals())


for _fragment in _FRAGMENTS:
    _exec_fragment(_fragment)
del _fragment
