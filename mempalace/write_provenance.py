"""Server-assigned provenance for stored drawers.

A drawer records how its text reached the palace in three metadata fields:

``trust``
    ``agent`` for text a client chose to store through a write tool, ``mined``
    for text copied out of a file or a transcript.
``written_via``
    The channel the server saw the write arrive on: ``mcp``, ``hook``,
    ``miner``, or ``api`` for an in-process caller of a write tool.
``written_by_client``
    The name the MCP client gave for itself, or ``""``.

The first two come only from the code path that ran, never from an argument, so
a caller cannot mark its own write as anything else. The client name is
self-asserted: it says which client *said* it wrote the drawer, and nothing
here derives ``trust`` from it.

Drawers from before these fields are described at read time. A miner's rows are
recognised by the metadata it already stamped; every other one is ``unknown``,
which is its own answer and not a guess at ``agent`` or ``mined``.

This module imports only the standard library at load time, because the stdio
proxies use it without loading the storage stack.
"""

from __future__ import annotations

import contextlib
import contextvars
from typing import Mapping, NamedTuple, Optional

TRUST_KEY = "trust"
CHANNEL_KEY = "written_via"
CLIENT_KEY = "written_by_client"

TRUST_AGENT = "agent"
TRUST_MINED = "mined"
TRUST_UNKNOWN = "unknown"
TRUST_LEVELS = (TRUST_AGENT, TRUST_MINED, TRUST_UNKNOWN)

CHANNEL_MCP = "mcp"
CHANNEL_HOOK = "hook"
CHANNEL_MINER = "miner"
CHANNEL_API = "api"

# A hook copies the session's own messages; no agent picks what it files.
_TRUST_BY_CHANNEL = {
    CHANNEL_MCP: TRUST_AGENT,
    CHANNEL_API: TRUST_AGENT,
    CHANNEL_HOOK: TRUST_MINED,
    CHANNEL_MINER: TRUST_MINED,
}

# Where MCP puts the caller's ``Implementation`` on a request.
CLIENT_INFO_META_KEY = "io.modelcontextprotocol/clientInfo"
_MAX_CLIENT_NAME = 64

# Producers (see ``retention.drawer_producer``) that copy text from a source.
_MINED_PRODUCERS = frozenset(
    {"project", "format", "convo", "convo_registry", "sweep", "diary", "adapter"}
)


class _Writer(NamedTuple):
    channel: str
    client: str


_API_WRITER = _Writer(CHANNEL_API, "")
_writer: contextvars.ContextVar[_Writer] = contextvars.ContextVar(
    "mempalace_writer", default=_API_WRITER
)


def clean_client_name(name: object) -> str:
    """``name`` as one short printable line, or ``""`` when it is not a name."""
    if not isinstance(name, str):
        return ""
    # Bounded first: the name is untrusted and may be of any length.
    printable = "".join(ch if ch.isprintable() else " " for ch in name[: _MAX_CLIENT_NAME * 4])
    return " ".join(printable.split())[:_MAX_CLIENT_NAME].rstrip()


def _client_name(info: object) -> str:
    return clean_client_name(info.get("name")) if isinstance(info, Mapping) else ""


def request_client(params: object) -> str:
    """The client name a request's ``_meta`` carries, or ``""``."""
    meta = params.get("_meta") if isinstance(params, Mapping) else None
    return _client_name(meta.get(CLIENT_INFO_META_KEY)) if isinstance(meta, Mapping) else ""


@contextlib.contextmanager
def writing_via(channel: str, client: str = ""):
    """Attribute the drawer writes made inside the block to ``channel``."""
    if channel not in _TRUST_BY_CHANNEL:
        raise ValueError(f"unknown write channel {channel!r}")
    token = _writer.set(_Writer(channel, clean_client_name(client)))
    try:
        yield
    finally:
        _writer.reset(token)


def current_client() -> str:
    """The client the running write is attributed to, or ``""``."""
    return _writer.get().client


def _stamp(writer: _Writer) -> dict:
    # Every key is always present: Chroma merges metadata into an existing
    # row, so a key left out would keep what the previous writer stored.
    return {
        TRUST_KEY: _TRUST_BY_CHANNEL[writer.channel],
        CHANNEL_KEY: writer.channel,
        CLIENT_KEY: writer.client,
    }


def write_stamp() -> dict:
    """The metadata fields for a drawer written now."""
    return _stamp(_writer.get())


def miner_stamp() -> dict:
    """The metadata fields for a conversation turn filed as it happens."""
    return _stamp(_Writer(CHANNEL_MINER, ""))


def drawer_trust(meta: Optional[Mapping]) -> str:
    """The trust level of a stored drawer: one of :data:`TRUST_LEVELS`."""
    from .retention import REWRITTEN_KEY, drawer_producer

    meta = meta or {}
    stored = meta.get(TRUST_KEY)
    if stored is not None:
        return stored if stored in (TRUST_AGENT, TRUST_MINED) else TRUST_UNKNOWN
    if drawer_producer(meta) in _MINED_PRODUCERS and not meta.get(REWRITTEN_KEY):
        return TRUST_MINED
    # A mined drawer rewritten before these fields holds somebody else's text.
    return TRUST_UNKNOWN


def drawer_provenance(meta: Optional[Mapping]) -> dict:
    """``{trust, written_via, client}`` for a stored drawer, for a response."""
    meta = meta or {}
    trust = drawer_trust(meta)
    channel = meta.get(CHANNEL_KEY)
    if channel not in _TRUST_BY_CHANNEL:
        channel = CHANNEL_MINER if trust == TRUST_MINED else None
    return {
        "trust": trust,
        "written_via": channel,
        "client": clean_client_name(meta.get(CLIENT_KEY)) or None,
    }


def parse_exclude_trust(value) -> frozenset:
    """Validate an ``exclude_trust`` filter. ``None`` or empty excludes nothing."""
    if not value:
        return frozenset()
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError("exclude_trust must be a list of trust levels")
    unknown = [level for level in value if level not in TRUST_LEVELS]
    if unknown:
        raise ValueError(
            f"exclude_trust accepts {', '.join(TRUST_LEVELS)}; got "
            + ", ".join(repr(level) for level in unknown)
        )
    return frozenset(value)


class StdioClient:
    """Remembers who one stdio session's client said it is.

    A client names itself once, in ``initialize``, but a hub serves many
    sessions over stateless HTTP and never links that request to a later
    write. The process that owns the pipe does know, so it adds the name to
    each ``tools/call``. A request that already names its client keeps it.
    """

    def __init__(self) -> None:
        self.name = ""

    def tag(self, request):
        """Return ``request``, naming the client when it is a ``tools/call``."""
        if not isinstance(request, dict) or not isinstance(request.get("params"), dict):
            return request
        params = request["params"]
        if request.get("method") == "initialize":
            self.name = _client_name(params.get("clientInfo"))
            return request
        if request.get("method") != "tools/call" or not self.name or request_client(params):
            return request
        meta = params.get("_meta")
        meta = dict(meta) if isinstance(meta, dict) else {}
        meta[CLIENT_INFO_META_KEY] = {"name": self.name}
        return {**request, "params": {**params, "_meta": meta}}


# One stdio process serves one client.
stdio_client = StdioClient()
