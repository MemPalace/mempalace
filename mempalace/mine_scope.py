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
* A hub other machines can reach (a network bind, or a loopback bind a proxy
  publishes) mines only under the roots the operator lists in
  ``MEMPALACE_MINE_ALLOWED_ROOTS`` (separated by ``os.pathsep``) or in
  ``config.json`` ``mine_allowed_roots``, for every caller, local ones
  included: nothing in a request proves it came from this machine. With none
  listed it mines nothing. A loopback-only hub also confines a request that
  carries proxy headers or comes from a non-loopback peer.
* Once roots are listed they confine every ``mempalace_mine`` call, stdio
  included, which is the switch for a hub behind a proxy or forwarder that
  leaves no trace in the request. Without roots, stdio and a loopback-only hub
  mine any directory the user can read: whoever reaches them already holds
  that access. The direct CLI and the local daemon's mine job do not go
  through this check; they only run as the user, on this machine.

Paths are compared both as canonical strings and by file identity
(``st_dev``/``st_ino``), so an extended-length (``\\?\\``) or UNC spelling on Windows, or a case
variant on a case-insensitive macOS volume, names the same protected place.

Keep this module import-light: the hub imports it, and hooks reach it through
the CLI.
"""

from __future__ import annotations

import contextvars
import os
from typing import Iterable, Optional

ALLOWED_ROOTS_ENV = "MEMPALACE_MINE_ALLOWED_ROOTS"
ALLOWED_ROOTS_KEY = "mine_allowed_roots"

# Set by the HTTP transport around one request: True when the request may come
# from another machine. Tool handlers run on the request's own thread, so the
# value is scoped to that request.
network_request: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "mempalace_mine_network_request", default=False
)


def _resolved(path) -> str:
    """Absolute, symlink-resolved ``path`` with Windows' extended prefix removed."""
    resolved = os.path.abspath(os.path.realpath(os.path.expanduser(str(path))))
    if os.name == "nt":
        if resolved.startswith("\\\\?\\UNC\\"):
            resolved = "\\\\" + resolved[len("\\\\?\\UNC\\") :]
        elif resolved.startswith("\\\\?\\"):
            resolved = resolved[len("\\\\?\\") :]
    return resolved


def _canonical(path) -> str:
    return os.path.normcase(_resolved(path))


def _identity(path: str):
    try:
        st = os.stat(path)
    except (OSError, ValueError):
        return None
    if not st.st_ino:
        # Some filesystems report no file id; the string check still applies.
        return None
    return (st.st_dev, st.st_ino)


def _lineage(path: str):
    """``path`` and each of its parents, up to the root."""
    current = path
    while True:
        yield current
        parent = os.path.dirname(current)
        if not parent or parent == current:
            return
        current = parent


class _Place:
    """One path, by canonical string and by the file identity of it and its parents."""

    def __init__(self, path):
        self.resolved = _resolved(path)
        self.canonical = os.path.normcase(self.resolved)
        self.identity = _identity(self.resolved)

    def ids_up(self):
        for step in _lineage(self.resolved):
            ident = _identity(step)
            if ident is not None:
                yield ident


def _contains(parent: _Place, child: _Place) -> bool:
    """True when ``child`` is ``parent`` or lies below it."""
    try:
        if os.path.commonpath([parent.canonical, child.canonical]) == parent.canonical:
            return True
    except ValueError:
        # Different drives or path forms: fall through to the identity check.
        pass
    return parent.identity is not None and parent.identity in set(child.ids_up())


def _peer_token_files(palace_path: str) -> list[str]:
    """The ``token_file`` of every sync peer in the palace's peers.json."""
    if not palace_path:
        return []
    from .transport import load_peers

    try:
        peers = load_peers(palace_path)
    except (OSError, ValueError):
        # A malformed peers.json fails sync loudly on its own; it must not
        # stop a mine, and it names no file a mine could reach through it.
        return []
    return [str(p.get("token_file") or "") for p in peers if str(p.get("token_file") or "").strip()]


def protected_paths(config, extra: Iterable = ()) -> list[tuple[str, _Place]]:
    """``(label, place)`` for every location a mine must not read.

    ``extra`` adds credential files the caller knows of, such as the hub's TLS
    key from its command line.
    """
    from . import paths

    found: list[tuple[str, _Place]] = []

    def add(label: str, path) -> None:
        if not path or not str(path).strip():
            return
        try:
            found.append((label, _Place(str(path))))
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
    # Every secret MemPalace reads from a file, and the hub's TLS key and
    # certificate. Only these: other *_FILE settings (MEMPALACE_LOG_FILE,
    # MEMPALACE_MAX_CHUNKS_PER_FILE) are not credentials.
    from .secret_env import SECRET_ENV_VARS, secret_file_env

    for name in SECRET_ENV_VARS:
        add(
            "a credential file MemPalace is configured with",
            os.environ.get(secret_file_env(name), ""),
        )
    for name in ("MEMPALACE_MCP_TLS_KEY", "MEMPALACE_MCP_TLS_CERT"):
        add("a credential file MemPalace is configured with", os.environ.get(name, ""))
    for path in _peer_token_files(getattr(config, "palace_path", "") or ""):
        add("a credential file MemPalace is configured with", path)
    for path in extra:
        add("a credential file MemPalace is configured with", path)
    return found


def _roots_setting(config) -> tuple[list[_Place], list[str], bool]:
    """``(roots, invalid entries, whether any were set)``: the env list, else ``config.json``."""
    raw = os.environ.get(ALLOWED_ROOTS_ENV, "")
    if raw.strip():
        entries: Iterable = raw.split(os.pathsep)
    else:
        entries = getattr(config, ALLOWED_ROOTS_KEY, None) or []
    roots: list[_Place] = []
    invalid: list[str] = []
    configured = False
    for entry in entries:
        text = os.path.expanduser(str(entry).strip())
        if not text:
            continue
        configured = True
        if os.path.isabs(text):
            roots.append(_Place(text))
        else:
            invalid.append(str(entry))
    return roots, invalid, configured or bool(raw.strip())


def allowed_roots(config) -> list[_Place]:
    """Allowed mine roots: the env list, else ``config.json``.

    A root must be absolute, to name one place whatever the hub's working
    directory is; :func:`mine_source_refusal` refuses every mine while any
    entry is not.
    """
    return _roots_setting(config)[0]


def include_ignored_refusal(include_ignored) -> Optional[str]:
    """An error for ``include_ignored`` entries that climb out of the source.

    The miner matches entries against paths relative to the source and strips
    a leading ``/``, so only a ``..`` segment can try to name something above
    it; refuse that rather than rely on it never matching.
    """
    for entry in include_ignored or []:
        if ".." in str(entry).strip().replace("\\", "/").split("/"):
            return f"include_ignored entries must stay inside the source, not {entry!r}"
    return None


def mine_source_refusal(source: str, config, extra_protected: Iterable = ()) -> Optional[str]:
    """Why ``source`` may not be mined, or None when it may."""
    target = _Place(source)
    for label, protected in protected_paths(config, extra_protected):
        if _contains(protected, target):
            return f"refusing to mine {source!r}: it is inside {label}, which holds MemPalace's own data and credentials"
        if _contains(target, protected):
            return (
                f"refusing to mine {source!r}: it contains {label}, which holds MemPalace's "
                "own data and credentials; mine a narrower directory"
            )
    roots, invalid, configured = _roots_setting(config)
    if invalid or (configured and not roots):
        # A mistyped setting must not leave mines unconfined: fail closed.
        shown = ", ".join(repr(e) for e in invalid) or "no usable entry"
        return (
            f"refusing to mine: the allowed mine roots ({ALLOWED_ROOTS_ENV} / config.json "
            f"{ALLOWED_ROOTS_KEY!r}) must be absolute paths, got {shown}; fix the setting"
        )
    if network_request.get() or roots:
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
