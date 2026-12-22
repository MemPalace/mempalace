"""Where MemPalace keeps its own files.

Two roots, kept apart on purpose:

* The **config directory** follows the XDG Base Directory Specification with
  back-compat for existing installs:

    1. ``$MEMPALACE_CONFIG_DIR`` if set (explicit override, used by tests and CI)
    2. ``~/.mempalace`` if it holds settings, or if it holds a palace and the
       XDG directory below holds no settings
    3. ``$XDG_CONFIG_HOME/mempalace`` if ``XDG_CONFIG_HOME`` is set and absolute
    4. ``~/.config/mempalace``

  ``hooks/antigravity/lib/common.sh`` and
  ``plugins/mempalace/scripts/hook-common.mjs`` resolve it the same way.

* The **state home** is always ``~/.mempalace``: hook state, locks, hub and
  daemon state, watch cursors, the entity registries and the legacy defaults
  live there whatever the config directory resolves to.

``DIRNAME`` is also the name of the metadata directory MemPalace writes inside
a project or palace (``<palace>/.mempalace/origin.json``).

Keep this module import-light: hooks import it on their startup budget.
"""

import os
from pathlib import Path
from typing import Optional

DIRNAME = ".mempalace"

# Files that mark a directory as the one an install keeps its settings in,
# rather than an empty or leftover directory. Any one is enough.
_SETTINGS_FILES = ("config.json", "people_map.json")


def state_home(home: Optional[str] = None) -> Path:
    """``~/.mempalace`` (or ``<home>/.mempalace`` when ``home`` is given)."""
    base = Path(home) if home is not None else Path.home()
    return base / DIRNAME


def state_path(*parts: str, home: Optional[str] = None) -> Path:
    """A path under the state home."""
    return state_home(home).joinpath(*parts)


def state_str(*parts: str) -> str:
    """``~/.mempalace/<parts>`` expanded exactly as ``os.path.expanduser`` does.

    Some long-standing defaults were built that way (forward slashes kept on
    Windows); this keeps their strings identical.
    """
    return os.path.expanduser("/".join(("~", DIRNAME) + parts))


def display_state_path(*parts: str) -> str:
    """``~/.mempalace/<parts>`` unexpanded, for defaults shown to users."""
    return "/".join(("~", DIRNAME) + parts)


def default_palace_path() -> str:
    """The legacy default palace location, ``~/.mempalace/palace``."""
    return state_str("palace")


KNOWLEDGE_GRAPH_FILENAME = "knowledge_graph.sqlite3"


def legacy_knowledge_graph_path() -> str:
    """``~/.mempalace/knowledge_graph.sqlite3``, the legacy default palace's graph."""
    return state_str(KNOWLEDGE_GRAPH_FILENAME)


def historical_knowledge_graph_path(
    palace_path: str, legacy: Optional[str] = None, explicit: bool = False
) -> Optional[str]:
    """The graph earlier releases used for ``palace_path``, when not its own file.

    A caller's own older layout (``legacy``) first. Otherwise
    ``~/.mempalace/knowledge_graph.sqlite3``, which served the legacy default
    palace and every palace selected through ``MEMPALACE_PALACE_PATH`` or
    ``config.json``; a palace named with ``--palace`` (``explicit``) always
    kept its graph inside itself.
    """
    if legacy is not None:
        return legacy
    if not explicit or same_path(palace_path, default_palace_path()):
        return legacy_knowledge_graph_path()
    return None


def knowledge_graph_has_rows(path: str) -> bool:
    """True when the graph at ``path`` holds an entity or a triple.

    A file that exists but cannot be read counts as holding rows, so it is
    never passed over for another graph.
    """
    if not os.path.isfile(path):
        return False
    import sqlite3

    try:
        conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return True
    try:
        for table in ("triples", "entities"):
            try:
                if conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]:
                    return True
            except sqlite3.OperationalError as exc:
                if "no such table" not in str(exc):
                    return True
        return False
    except sqlite3.Error:
        return True
    finally:
        conn.close()


def knowledge_graph_path(
    palace_path: str, legacy: Optional[str] = None, explicit: bool = False
) -> str:
    """The knowledge graph that belongs to ``palace_path``, for reads and writes.

    The palace-local ``knowledge_graph.sqlite3`` when it holds facts. Otherwise
    the graph this palace used before (see
    :func:`historical_knowledge_graph_path`) when that one holds facts, so its
    facts never split across two files. Otherwise the palace-local path.
    Graphs are never merged, and no file is created here.
    """
    local = os.path.join(palace_path, KNOWLEDGE_GRAPH_FILENAME)
    other = historical_knowledge_graph_path(palace_path, legacy=legacy, explicit=explicit)
    if (
        other is not None
        and os.path.isfile(other)
        and not same_path(other, local)
        and not knowledge_graph_has_rows(local)
        and knowledge_graph_has_rows(other)
    ):
        return other
    return local


def same_path(a: str, b: str) -> bool:
    """True when ``a`` and ``b`` name the same location."""
    return os.path.normcase(canonical_palace_path(a)) == os.path.normcase(canonical_palace_path(b))


def lock_dir() -> str:
    """Directory holding the per-file and per-palace mine locks."""
    return str(state_path("locks"))


def _holds_settings(directory: Path) -> bool:
    return any((directory / name).is_file() for name in _SETTINGS_FILES)


def _legacy_palace_has_store() -> bool:
    """True if ``~/.mempalace/palace`` is a palace, not an empty directory.

    A bare ``palace`` directory created by another tool must not hijack the
    XDG path, so the palace only counts when it holds a ChromaDB store.
    """
    return state_path("palace", "chroma.sqlite3").is_file()


def _config_dir_override() -> Optional[Path]:
    env_dir = os.environ.get("MEMPALACE_CONFIG_DIR")
    if env_dir and env_dir.strip():
        return Path(env_dir).expanduser()
    return None


def _xdg_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and xdg.strip():
        xdg_path = Path(xdg).expanduser()
        # Per the XDG spec, relative paths are invalid and ignored.
        if xdg_path.is_absolute():
            return xdg_path / "mempalace"

    return Path.home() / ".config" / "mempalace"


def config_dir() -> Path:
    """The config directory; see the module docstring for the order."""
    override = _config_dir_override()
    if override is not None:
        return override

    legacy = state_home()
    if _holds_settings(legacy):
        return legacy

    # A store alone does not say whose it is: an install that keeps its
    # settings in the XDG directory can have its palace here, and its first
    # write must not switch it to a directory without those settings.
    xdg = _xdg_config_dir()
    if _legacy_palace_has_store() and not _holds_settings(xdg):
        return legacy
    return xdg


def config_palace_path(directory: Path) -> Path:
    """The palace of an install whose settings, in ``directory``, name none.

    ``<directory>/palace``, except that a store in ``~/.mempalace/palace``
    makes that one the default whichever directory holds the settings.
    """
    if _config_dir_override() is None and _legacy_palace_has_store():
        return state_path("palace")
    return directory / "palace"


def canonical_palace_path(palace_path: str) -> str:
    """Absolute, symlink-resolved form of ``palace_path``."""
    return os.path.abspath(os.path.realpath(os.path.expanduser(palace_path)))


def palace_key(palace_path: str, length: int = 24) -> str:
    """Stable per-palace key used to name hub, daemon and lock state."""
    import hashlib

    normalized = os.path.normcase(canonical_palace_path(palace_path))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:length]
