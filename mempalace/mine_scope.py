"""Which host paths ``mempalace_mine`` may read.

A mine reads every eligible file under its source and files it as drawers that
search returns verbatim, so the source decides what a caller can read. Two
rules apply:

* MemPalace's own files are never a mine source, on any transport: the palace
  (its ``peers.json`` holds peer bearer tokens), the config directory
  (``config.json`` can hold backend credentials), the state home
  ``~/.mempalace`` (the hub's and the daemon's bearer tokens), the daemon state
  root and the file a hub token is read from. A source inside one of them, or
  one that contains one, is refused.
* A hub other machines can reach mines only under the roots its operator lists
  in ``MEMPALACE_MINE_ALLOWED_ROOTS`` (separated by ``os.pathsep``) or in
  ``config.json`` ``mine_allowed_roots``. With none listed it mines nothing.
  A hub only this machine can reach, stdio and the CLI keep mining any
  directory the user can read: whoever reaches them already holds that access.

Keep this module import-light: the hub imports it, and hooks reach it through
the CLI.
"""

from __future__ import annotations

import contextvars
import os
from typing import Iterable, Optional

ALLOWED_ROOTS_ENV = "MEMPALACE_MINE_ALLOWED_ROOTS"
ALLOWED_ROOTS_KEY = "mine_allowed_roots"

# Set by the HTTP transport around one request: True when the hub serving it
# is reachable from other machines. Tool handlers run on the request's own
# thread, so the value is scoped to that request.
network_request: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mempalace_mine_network_request", default=False
)


def _canonical(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.realpath(os.path.expanduser(str(path)))))


def _contains(parent: str, child: str) -> bool:
    """True when canonical ``child`` is ``parent`` or lies below it."""
    try:
        return os.path.commonpath([parent, child]) == parent
    except ValueError:
        # Different drives, or one path relative: neither contains the other.
        return False


def protected_paths(config) -> list[tuple[str, str]]:
    """``(label, canonical path)`` for every location a mine must not read."""
    from . import paths

    found: list[tuple[str, str]] = []

    def add(label: str, path) -> None:
        if not path or not str(path).strip():
            return
        try:
            found.append((label, _canonical(str(path))))
        except (OSError, ValueError, RuntimeError):
            pass

    add("the palace", getattr(config, "palace_path", "") or "")
    add("the config directory", getattr(config, "config_dir", None))
    try:
        add("the config directory", paths.config_dir())
        add("the MemPalace state directory", paths.state_home())
    except (OSError, RuntimeError, KeyError):
        # No resolvable home directory: nothing there to protect.
        pass
    add("the daemon state directory", os.environ.get("MEMPALACE_DAEMON_STATE_ROOT", ""))
    add("the hub token file", os.environ.get("MEMPALACE_MCP_HTTP_TOKEN_FILE", ""))
    return found


def allowed_roots(config) -> list[str]:
    """Canonical allowed mine roots: the env list, else ``config.json``.

    Relative entries are ignored: a root must name one place whatever the
    hub's working directory is.
    """
    raw = os.environ.get(ALLOWED_ROOTS_ENV, "")
    if raw.strip():
        entries: Iterable = raw.split(os.pathsep)
    else:
        entries = getattr(config, ALLOWED_ROOTS_KEY, None) or []
    roots = []
    for entry in entries:
        text = os.path.expanduser(str(entry).strip())
        if text and os.path.isabs(text):
            roots.append(_canonical(text))
    return roots


def include_ignored_refusal(include_ignored) -> Optional[str]:
    """An error for ``include_ignored`` entries that point outside the source."""
    for entry in include_ignored or []:
        text = str(entry).strip().replace("\\", "/")
        if text.startswith("/") or os.path.isabs(text) or (len(text) > 1 and text[1] == ":"):
            return f"include_ignored entries must be project-relative paths, not {entry!r}"
        if ".." in text.split("/"):
            return f"include_ignored entries must stay inside the source, not {entry!r}"
    return None


def mine_source_refusal(source: str, config) -> Optional[str]:
    """Why ``source`` may not be mined, or None when it may."""
    target = _canonical(source)
    for label, protected in protected_paths(config):
        if _contains(protected, target):
            return f"refusing to mine {source!r}: it is inside {label}, which holds MemPalace's own data and credentials"
        if _contains(target, protected):
            return (
                f"refusing to mine {source!r}: it contains {label}, which holds MemPalace's "
                "own data and credentials; mine a narrower directory"
            )
    if network_request.get():
        roots = allowed_roots(config)
        if not roots:
            return (
                "this hub is reachable from other machines, so it mines only under allowed "
                f"roots, and none are set: list them in {ALLOWED_ROOTS_ENV} (separated by "
                f"{os.pathsep!r}) or in config.json {ALLOWED_ROOTS_KEY!r} on the hub's host"
            )
        if not any(_contains(root, target) for root in roots):
            return (
                f"refusing to mine {source!r}: it is outside the allowed mine roots this hub's "
                f"operator set ({ALLOWED_ROOTS_ENV} / config.json {ALLOWED_ROOTS_KEY!r})"
            )
    return None
