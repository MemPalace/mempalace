"""``PalaceContext`` facade passed to source adapters (RFC 002 §9).

Bundles the palace-side surface an adapter needs during :meth:`ingest`:
drawer collection, closet collection, knowledge graph, palace config, and
progress hooks. Adapters receive a ``PalaceContext`` instance and MUST NOT
import ``mempalace.palace`` directly — that coupling is what the facade
exists to prevent.

This module publishes the shape third-party adapters target. Core's mine
loop will construct a concrete ``PalaceContext`` and pass it to adapters
when the filesystem/conversations miners are migrated onto ``BaseSourceAdapter``
in a follow-up PR; until then, no in-tree code constructs one, but the
contract is stable.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from ..source_identity import source_directory_identity
from .base import DrawerRecord


class _CollectionLike(Protocol):
    """Minimum of :class:`mempalace.backends.BaseCollection` adapters rely on.

    Declared as a Protocol so tests and third-party adapters can substitute
    any object with compatible method signatures without importing the
    concrete backend. See ``mempalace/backends/base.py`` for the full surface.
    """

    def add(self, **kwargs: Any) -> None: ...
    def upsert(self, **kwargs: Any) -> None: ...
    def query(self, **kwargs: Any) -> Any: ...
    def get(self, **kwargs: Any) -> Any: ...
    def delete(self, **kwargs: Any) -> None: ...
    def count(self) -> int: ...


class _KnowledgeGraphLike(Protocol):
    def add_triple(self, subject: str, predicate: str, obj: str, **kwargs: Any) -> Any: ...


# Progress hook signature: ``fn(event_name, **details) -> None``.
ProgressHook = Callable[..., None]


@dataclass
class PalaceContext:
    """Per-mine-invocation facade passed to :meth:`BaseSourceAdapter.ingest`.

    Fields:
        drawer_collection: The palace's drawer collection (via RFC 001 backend).
        closet_collection: The palace's closet collection, or ``None`` if the
            palace has no closets yet. Adapters should not write to this
            directly; core builds closets post-step (RFC 002 §1.7).
        knowledge_graph: The palace's SQLite knowledge graph. Adapters
            advertising ``supports_kg_triples`` call ``add_triple`` on it.
        palace_path: Filesystem root of the palace (convenience; same as
            ``backend.PalaceRef.local_path``).
        config: Palace config object (hall keywords, rooms list, privacy
            floor, etc.). Shape is the existing :class:`MempalaceConfig`.
        adapter_name: Name of the adapter currently ingesting; populated by
            core so drawers can carry ``metadata["adapter_name"]``.
        adapter_version: Version of the adapter currently ingesting.
        progress_hooks: Optional callables core invokes on progress events.
        agent: Who started the mine (``--agent``); recorded as ``added_by``.
        requested_wing: The wing the user asked for (``--wing``), or ``None``.
            Adapters read it from ``SourceRef.options["wing"]``; core uses its
            copy to leave filed drawers in place and to report the exceptions.

    Methods are intentionally thin wrappers so the concrete mine loop in
    core can swap implementations without changing adapter code.
    """

    drawer_collection: _CollectionLike
    knowledge_graph: _KnowledgeGraphLike
    palace_path: str
    closet_collection: Optional[_CollectionLike] = None
    config: Optional[Any] = None
    adapter_name: str = ""
    adapter_version: str = ""
    progress_hooks: list[ProgressHook] = field(default_factory=list)
    agent: str = ""
    requested_wing: Optional[str] = None

    # Internal: flag set by :meth:`skip_current_item` and checked by the core
    # mine loop between yields. Not part of the adapter-facing contract; the
    # adapter only needs to know that calling :meth:`skip_current_item` stops
    # drawer emission for the current ``SourceItemMetadata``.
    _skip_requested: bool = False

    # Internal: drawers whose wing the user would not expect, for the mine
    # loop to report. See :meth:`_settle_wing`.
    _wing_not_applied: Counter = field(default_factory=Counter)
    _wing_kept: Counter = field(default_factory=Counter)
    _wing_changed: Counter = field(default_factory=Counter)

    # ------------------------------------------------------------------
    # Adapter-facing surface
    # ------------------------------------------------------------------

    def upsert_drawer(self, record: DrawerRecord) -> None:
        """Persist a ``DrawerRecord`` to the drawer collection.

        Applies the spec-mandated ``adapter_name`` and ``adapter_version``
        metadata stamps (§5.1), which an adapter may set for itself, and the
        ``source_dir_ino`` stamp core records for every drawer that names a
        source file (§5.1), which it may not: that one is a reading of
        this machine's filesystem, and a value from anywhere else would be a
        number ``sync`` weighs a removal against.

        ``route_hint`` fills the ``wing``/``room``/``hall`` the metadata leaves
        out (§2.5), and ``agent`` is recorded as ``added_by`` unless the adapter
        names one.
        """
        meta = dict(record.metadata)
        if record.route_hint is not None:
            for key in ("wing", "room", "hall"):
                value = getattr(record.route_hint, key)
                if value and not meta.get(key):
                    meta[key] = value
        meta.setdefault("source_file", record.source_file)
        meta.setdefault("chunk_index", record.chunk_index)
        # A drawer an adapter files names a source the same way a mined one
        # does, and ``sync`` decides both by the same rule. A source
        # that is not a path on this machine stats to nothing and records
        # nothing, which is what a drawer with no identity already means.
        #
        # Read from ``meta`` after the ``setdefault`` above, since that leaves
        # an adapter's own ``source_file`` in place where it set one, and from
        # ``meta`` again on the way in rather than defaulted: the key means
        # "the inode core read from the directory this row names", and neither
        # a different path nor a value an adapter supplied would be that.
        #
        # Read per drawer rather than held for the run. An adapter can file
        # for as long as it likes, and a directory replaced while it does
        # would go on being described by the answer its first drawer got.
        # ``file_conversation_exchange`` and ``miner.add_drawer`` read it per
        # drawer for the same reason.
        identity = source_directory_identity(meta["source_file"])
        if identity:
            meta["source_dir_ino"] = identity
        else:
            meta.pop("source_dir_ino", None)
        if self.adapter_name:
            meta.setdefault("adapter_name", self.adapter_name)
        if self.adapter_version:
            meta.setdefault("adapter_version", self.adapter_version)
        if self.agent:
            meta.setdefault("added_by", self.agent)
        drawer_id = _build_drawer_id(record)
        surprise = self._settle_wing(drawer_id, meta)
        self.drawer_collection.upsert(
            documents=[record.content],
            ids=[drawer_id],
            metadatas=[meta],
        )
        # Counted after the write, so a drawer that failed is not reported.
        if surprise is not None:
            counter, wing = surprise
            counter[wing] += 1

    def _settle_wing(self, drawer_id: str, meta: dict) -> Optional[tuple[Counter, Any]]:
        """Keep a filed drawer in its wing when ``--wing`` names another one.

        The drawer id does not contain the wing, so writing the requested wing
        over a drawer filed earlier would move it. Without ``--wing`` the
        adapter's own routing stands, as before, and a change is only reported.
        An adapter that gives no wing never takes a drawer out of the one it
        has: Chroma would keep the old wing and sqlite_exact would drop it.

        Returns the counter and key to report the drawer under, if any.
        """
        wing = meta.get("wing")
        existing = self.drawer_collection.get(ids=[drawer_id], include=["metadatas"])
        stored = next((m.get("wing") for m in existing.get("metadatas") or [] if m), None)
        asked = self.requested_wing
        moves = bool(stored) and stored != wing
        if moves and (asked or not wing):
            meta["wing"] = stored
            return (self._wing_kept, stored) if asked and stored != asked else None
        if moves:
            return self._wing_changed, (stored, wing)
        return (self._wing_not_applied, wing) if asked and wing != asked else None

    def skip_current_item(self) -> None:
        """Signal to core that the current ``SourceItemMetadata`` is up-to-date
        and no drawers should be emitted for it. Core resets the flag after
        advancing past the item."""
        self._skip_requested = True

    def emit(self, event: str, **details: Any) -> None:
        """Invoke each registered progress hook with ``(event, **details)``."""
        for hook in self.progress_hooks:
            try:
                hook(event, **details)
            except Exception:  # pragma: no cover - hook errors never fail mine
                import logging

                logging.getLogger(__name__).exception("progress hook failed on %r", event)


def _build_drawer_id(record: DrawerRecord) -> str:
    """Deterministic drawer id: ``<sha256(source_file)[:24]>_<chunk_index>``.

    Matches the shape existing miners rely on (``source_file`` + chunk index
    pair) while keeping the id chroma-safe (no separators that collide with
    existing metadata values). 96-bit SHA-256 prefix keeps collision risk
    negligible across corpora the size of a palace (sha1@64 bits was too
    close to the birthday bound for large ingests). Adapters that need a
    different id scheme can bypass :meth:`PalaceContext.upsert_drawer` and
    write through ``drawer_collection.upsert`` directly.
    """
    import hashlib

    digest = hashlib.sha256(record.source_file.encode("utf-8")).hexdigest()[:24]
    return f"{digest}_{record.chunk_index}"
