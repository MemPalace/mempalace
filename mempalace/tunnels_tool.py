"""Propose and prune cross-wing tunnels from the hallway graph.

The miner drops an entity tunnel for every entity that has hallways in two
wings. Before the audit repair session that meant tunnels on ``content`` and
``thinking`` and four copies of one link under different spellings, and
nothing to link wings that share no symbol. This module gives the user a
reviewable list instead:

* **propose** — rank shared entities by the weaker side of the link (the
  same rule the miner now uses), drop generic tokens, weak links and links
  that already exist, give every wing without a tunnel its strongest link
  before filling the rest by strength, and write
  ``<palace>/tunnels/proposal.json``; ``apply`` creates the approved rows
  through ``create_tunnel`` so they dedupe with everything else.
* **prune** — remove tunnels the audit counts as artifacts: generic tokens,
  endpoints whose wing no longer exists, and duplicate spellings of one
  link between the same two wings (the strongest survives). Palaces in one
  folder share ``tunnels.json``, so a tunnel that names a wing of another
  palace is kept and reported, not removed.
"""

from __future__ import annotations

import json
import logging
import os
from itertools import combinations
from typing import Iterable, Optional

from .config import MempalaceConfig, normalize_wing_name
from .fsio import atomic_write_json
from .hallways import entity_spelling_key, is_generic_entity, same_file_spelling
from .timeutil import utc_now_iso

logger = logging.getLogger(__name__)

PROPOSAL_SCHEMA_VERSION = 2
DEFAULT_MAX_TUNNELS = 60


def _norm_wing(wing: str) -> str:
    return normalize_wing_name(wing) or wing


def room_spelling_key(room: str) -> str:
    """Bucket key for a tunnel endpoint room: ``entity:src/main.zig`` and
    ``entity:main.zig`` share one.

    ``entity_spelling_key`` takes a basename, so the ``entity:`` prefix must
    come off first or a path spelling (``entity:src/main.zig`` → ``main``)
    and a bare one (``entity:main.zig`` → ``entity:main``) never match. The
    key is deliberately lossy — ``src/models/user.py`` and
    ``tests/fixtures/user.py`` share it too — so it only narrows the search;
    :class:`LinkIndex` decides with :func:`same_file_spelling`.
    """
    text = str(room or "")
    if text.startswith("entity:"):
        return "entity:" + entity_spelling_key(text[len("entity:") :])
    return entity_spelling_key(text)


def _link_key(wing_a: str, wing_b: str, room_a: str, room_b: str) -> tuple:
    """One key per link regardless of spelling or direction.

    Each endpoint stays a ``(wing, room)`` pair and the two pairs are sorted
    together, so ``A/x -> B/y`` and ``A/y -> B/x`` are two links, not one.
    """
    return tuple(
        sorted(
            (
                (_norm_wing(wing_a), room_spelling_key(room_a)),
                (_norm_wing(wing_b), room_spelling_key(room_b)),
            )
        )
    )


def tunnel_endpoints(tunnel: dict) -> Optional[tuple]:
    """``((wing, room), (wing, room))`` with wings normalized, or ``None``."""
    source, target = tunnel.get("source") or {}, tunnel.get("target") or {}
    wing_a, wing_b = str(source.get("wing") or ""), str(target.get("wing") or "")
    if not wing_a or not wing_b:
        return None
    return (
        (_norm_wing(wing_a), str(source.get("room") or "")),
        (_norm_wing(wing_b), str(target.get("room") or "")),
    )


def _rooms_match(a: str, b: str) -> bool:
    if a.startswith("entity:") and b.startswith("entity:"):
        return same_file_spelling(a[len("entity:") :], b[len("entity:") :])
    return room_spelling_key(a) == room_spelling_key(b)


def _entity_room_name(room: str) -> Optional[str]:
    text = str(room or "")
    if text.startswith("entity:"):
        return text[len("entity:") :]
    return None


def ambiguous_entity_spellings(spellings: Iterable[str]) -> set[str]:
    """Spellings that could name two or more distinct files in ``spellings``.

    Pairwise suffix matching is not transitive: bare ``CodeRouter.py`` matches
    both ``src/models/CodeRouter.py`` and ``tests/fixtures/CodeRouter.py``,
    while those two do not match each other. Treating the bare name as a
    duplicate of either would delete a real connection. A spelling is
    ambiguous when it ``same_file_spelling``-matches two hosts that are not
    the same file as each other.
    """
    by_key: dict[str, set[str]] = {}
    for spelling in spellings:
        by_key.setdefault(entity_spelling_key(spelling), set()).add(spelling)
    ambiguous: set[str] = set()
    for group in by_key.values():
        for spelling in group:
            hosts = [
                other
                for other in group
                if other != spelling and same_file_spelling(spelling, other)
            ]
            # Check every pair: a shared suffix such as models/CodeRouter.py
            # can match both src/models/CodeRouter.py and
            # tests/models/CodeRouter.py without making those the same file.
            if any(not same_file_spelling(a, b) for a, b in combinations(hosts, 2)):
                ambiguous.add(spelling)
    return ambiguous


class LinkIndex:
    """The links seen so far, matched the way a reader would.

    Two tunnels are one link when they join the same two wings through the
    same endpoints, whichever direction they were written and whichever
    spelling they use (``entity:main.zig`` / ``entity:src/main.zig``). Two
    files that only share a basename (``src/models/user.py`` and
    ``tests/fixtures/user.py``) are two links: deduping them as one would
    delete a real connection.

    ``ambiguous`` lists entity spellings that could name more than one file
    in the full endpoint set. Those only match an identical spelling, never
    a qualified path, so an ambiguous bare alias cannot erase both distinct
    links.
    """

    def __init__(self, ambiguous: Optional[Iterable[str]] = None) -> None:
        self._buckets: dict[tuple, list[tuple]] = {}
        self._ambiguous = frozenset(ambiguous or ())

    @staticmethod
    def _bucket(ends: tuple) -> tuple:
        (wing_a, room_a), (wing_b, room_b) = ends
        return _link_key(wing_a, wing_b, room_a, room_b)

    def _endpoint_match(self, a: str, b: str) -> bool:
        if not _rooms_match(a, b):
            return False
        ea, eb = _entity_room_name(a), _entity_room_name(b)
        if ea is not None and ea in self._ambiguous:
            return ea == eb
        if eb is not None and eb in self._ambiguous:
            return ea == eb
        return True

    def contains(self, ends: tuple) -> bool:
        (wa, ra), (wb, rb) = ends
        for (wa2, ra2), (wb2, rb2) in self._buckets.get(self._bucket(ends), []):
            if (
                wa == wa2
                and wb == wb2
                and self._endpoint_match(ra, ra2)
                and self._endpoint_match(rb, rb2)
            ):
                return True
            if (
                wa == wb2
                and wb == wa2
                and self._endpoint_match(ra, rb2)
                and self._endpoint_match(rb, ra2)
            ):
                return True
        return False

    def add(self, ends: tuple) -> None:
        self._buckets.setdefault(self._bucket(ends), []).append(ends)


def connection_spellings(tunnels: list, extra_entities: Iterable[str] = ()) -> list[str]:
    """Spellings from complete endpoints, plus the full proposal candidate set."""
    spellings = list(extra_entities)
    for tunnel in tunnels:
        if not isinstance(tunnel, dict):
            continue
        ends = tunnel_endpoints(tunnel)
        if ends:
            for _wing, room in ends:
                name = _entity_room_name(room)
                if name is not None:
                    spellings.append(name)
    return sorted(set(spellings))


def connection_index(
    tunnels: list, extra_entities: Iterable[str] = (), *, seed: bool = True
) -> LinkIndex:
    """Build spelling context before deciding whether any endpoint is an alias."""
    index = LinkIndex(ambiguous_entity_spellings(connection_spellings(tunnels, extra_entities)))
    if seed:
        for tunnel in tunnels:
            ends = tunnel_endpoints(tunnel) if isinstance(tunnel, dict) else None
            if ends:
                index.add(ends)
    return index


def propose_tunnels(
    hallways: list,
    existing_wings: Iterable[str],
    max_tunnels: int = DEFAULT_MAX_TUNNELS,
    min_count: Optional[int] = None,
    existing_tunnels: Optional[list] = None,
) -> dict:
    """Rank candidate cross-wing links, coverage first, then strength, capped.

    Links that already exist as tunnels are left out, so re-running after
    ``--yes`` proposes only what is still missing. Every wing that has no
    proposed link yet gets its strongest candidate before the remaining
    slots go to the strongest links overall; the audit's coverage measure
    is the share of linkable wings a tunnel reaches, and this ordering
    raises it fastest.
    """
    from .palace_graph import ENTITY_TUNNEL_MIN_COUNT, entity_tunnel_candidates

    wings = {_norm_wing(str(w)) for w in existing_wings}
    candidates = entity_tunnel_candidates(
        hallways, min_count=ENTITY_TUNNEL_MIN_COUNT if min_count is None else min_count
    )
    known = connection_index(existing_tunnels or [], candidates)
    rows = []
    for entity, per_wing in candidates.items():
        # ``per_wing`` is keyed by normalized wing; membership must be too, or
        # a hallway wing spelled ``foo-bar`` next to a drawer wing ``foo_bar``
        # silently loses its links.
        present = [(w, disp, n) for w, (disp, n) in per_wing.items() if w in wings]
        present.sort(key=lambda t: -t[2])
        room = f"entity:{entity}"
        for i in range(len(present)):
            for j in range(i + 1, len(present)):
                _, wing_a, n_a = present[i]
                _, wing_b, n_b = present[j]
                if known.contains(((_norm_wing(wing_a), room), (_norm_wing(wing_b), room))):
                    continue
                rows.append(
                    {
                        "entity": entity,
                        "wing_a": wing_a,
                        "wing_b": wing_b,
                        "strength": min(n_a, n_b),
                        "counts": {wing_a: n_a, wing_b: n_b},
                    }
                )
    rows.sort(key=lambda r: (-r["strength"], r["entity"], r["wing_a"], r["wing_b"]))

    # Pass 1: the strongest link for every wing that no chosen row reaches
    # yet, walking rows strongest-first so a wing's first link is its best.
    covered: set = set()
    for t in existing_tunnels or []:
        if isinstance(t, dict) and tunnel_endpoints(t):
            for end in (t.get("source") or {}, t.get("target") or {}):
                w = str(end.get("wing") or "")
                if w:
                    covered.add(normalize_wing_name(w) or w)
    chosen: list = []
    chosen_ids: set = set()
    for idx, row in enumerate(rows):
        if len(chosen) >= max_tunnels:
            break
        ends = {
            normalize_wing_name(row["wing_a"]) or row["wing_a"],
            normalize_wing_name(row["wing_b"]) or row["wing_b"],
        }
        if ends - covered:
            chosen.append(row)
            chosen_ids.add(idx)
            covered |= ends
    # Pass 2: fill the remaining slots by strength.
    for idx, row in enumerate(rows):
        if len(chosen) >= max_tunnels:
            break
        if idx not in chosen_ids:
            chosen.append(row)
            chosen_ids.add(idx)
    chosen.sort(key=lambda r: (-r["strength"], r["entity"], r["wing_a"], r["wing_b"]))
    return {
        "schema_version": PROPOSAL_SCHEMA_VERSION,
        "planned_at": utc_now_iso(),
        "candidates": len(rows),
        # Preserve names excluded by the cap/wing filter and existing aliases.
        "entity_spellings": connection_spellings(existing_tunnels or [], candidates),
        "tunnels": chosen,
    }


def proposal_path(config: MempalaceConfig) -> str:
    return os.path.join(config.palace_path, "tunnels", "proposal.json")


def save_proposal(config: MempalaceConfig, plan: dict) -> str:
    path = proposal_path(config)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_json(path, plan, private=False, follow_symlinks=False)
    return path


def load_proposal(config: MempalaceConfig) -> dict:
    with open(proposal_path(config), encoding="utf-8") as f:
        plan = json.load(f)
    rows = plan.get("tunnels")
    if not isinstance(rows, list) or not rows:
        raise ValueError("tunnel proposal has no tunnels")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"proposal row is not an object: {row!r}")
        for key in ("entity", "wing_a", "wing_b"):
            if not str(row.get(key) or "").strip():
                raise ValueError(f"proposal row is missing {key!r}: {row}")
    return plan


def apply_proposal(plan: dict, config: Optional[MempalaceConfig] = None) -> int:
    """Create the plan's tunnels; returns how many were created.

    The plan sat under review, so the tunnel file is read again here: a row
    whose link now exists under another spelling (``entity:main.py`` added
    while the plan says ``entity:src/main.py``) is skipped, as is a row that
    repeats an earlier row. ``create_tunnel`` dedupes only identical endpoint
    ids and would write both spellings.
    """
    from .palace_graph import _load_tunnels, create_tunnel

    spellings = plan.get("entity_spellings")
    if spellings is None:
        if plan.get("schema_version") == PROPOSAL_SCHEMA_VERSION:
            raise ValueError("tunnel proposal is missing entity_spellings; re-run propose")
        # Older plans cannot recover names omitted during selection. Keep their
        # existing compatibility behavior, but disclose that limitation.
        logger.warning(
            "Legacy tunnel proposal has no spelling context; re-run propose to refresh it"
        )
        spellings = []
    if not isinstance(spellings, list) or any(not isinstance(s, str) for s in spellings):
        raise ValueError("tunnel proposal has invalid entity_spellings")
    known = connection_index(
        _load_tunnels(config), [*spellings, *(row["entity"] for row in plan["tunnels"])]
    )
    created = 0
    for row in plan["tunnels"]:
        room = f"entity:{row['entity']}"
        ends = ((_norm_wing(row["wing_a"]), room), (_norm_wing(row["wing_b"]), room))
        if known.contains(ends):
            logger.info("Skipping approved tunnel %s: equivalent connection already exists", row)
            continue
        known.add(ends)
        create_tunnel(
            source_wing=row["wing_a"],
            source_room=room,
            target_wing=row["wing_b"],
            target_room=room,
            label=f"shared entity: {row['entity']}",
            kind="entity",
            config=config,
        )
        created += 1
    return created


def _sibling_claim(missing: set, sibling_wings: dict) -> Optional[str]:
    """Why another palace may own a tunnel whose ``missing`` wings are not here."""
    for name, wings in sibling_wings.items():
        for wing in sorted(missing & (wings or set())):
            return f"wing {wing!r} is in palace {name!r}"
    for name, wings in sibling_wings.items():
        if wings is None:
            return f"may belong to palace {name!r}, whose wings cannot be listed"
    return None


def prune_tunnels(
    tunnels: list,
    existing_wings: Iterable[str],
    sibling_wings: Optional[dict[str, Optional[set[str]]]] = None,
) -> tuple[list, dict]:
    """``(kept, report)`` — drop generic, dangling and duplicate-spelling tunnels.

    Wings compare through ``normalize_wing_name`` on both sides, the same
    way ``follow_tunnels`` resolves them, so a tunnel that still resolves
    is never counted as dangling.

    ``sibling_wings`` maps the name of each other palace that shares this
    tunnel file to its wings, or to ``None`` when they cannot be listed.
    Records do not say which palace wrote them, so a tunnel with a wing that
    is missing here is removed only when no sibling has that wing. The others
    stay, as ``(tunnel, reason)`` pairs in ``report["kept_shared"]``.
    """
    wings = {_norm_wing(str(w)) for w in existing_wings}
    siblings = {
        name: None if names is None else {_norm_wing(str(w)) for w in names}
        for name, names in (sibling_wings or {}).items()
    }
    kept_shared: list = []
    generic = dangling = duplicates = 0
    kept: list = []
    seen = connection_index(tunnels, seed=False)
    for t in sorted(
        (t for t in tunnels if isinstance(t, dict)),
        key=lambda t: -int(t.get("access_count") or 0),
    ):
        source, target = t.get("source") or {}, t.get("target") or {}
        missing = {_norm_wing(str(end.get("wing") or "")) for end in (source, target)} - wings
        claim = _sibling_claim(missing, siblings) if missing else None
        if claim:
            kept.append(t)
            kept_shared.append((t, claim))
            continue
        bad = False
        for end in (source, target):
            room = str(end.get("room") or "")
            if room.startswith("entity:") and is_generic_entity(room[len("entity:") :]):
                generic += 1
                bad = True
                break
            if _norm_wing(str(end.get("wing") or "")) not in wings:
                dangling += 1
                bad = True
                break
        if not bad:
            ends = tunnel_endpoints(t)
            if ends is not None:
                if seen.contains(ends):
                    duplicates += 1
                    bad = True
                else:
                    seen.add(ends)
        if not bad:
            kept.append(t)
    report = {
        "total": len(tunnels),
        "generic": generic,
        "dangling": dangling,
        "duplicates": duplicates,
        "removed": len(tunnels) - len(kept),
        "kept_shared": kept_shared,
    }
    return kept, report
