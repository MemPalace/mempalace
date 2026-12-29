"""
exporter.py — Export the palace as a browsable folder of markdown files.

Produces:
  output_dir/
    index.md              — table of contents
    wing_name/
      room_name.md        — one file per room, drawers as sections

Streams drawers in paginated batches so memory usage stays bounded
regardless of palace size.
"""

import errno
import os
import re
from collections import defaultdict
from datetime import datetime
from unicodedata import normalize
from urllib.parse import quote

from .metadata_types import is_bookkeeping
from .palace import get_collection
from .write_provenance import drawer_provenance

_INDEX_NAME = "index.md"


def _safe_path_component(name: str) -> str:
    """Sanitize a string for use as a directory/file name component."""
    name = re.sub(r'[/\\:*?"<>|]', "_", name)
    name = name.strip(". ")
    return name or "unknown"


def _claim_export_name(name: str, used: set[str], *, extension: str = "") -> str:
    """Allocate a name that stays distinct on case-insensitive filesystems."""
    stem = _safe_path_component(name)
    candidate = f"{stem}{extension}"
    suffix = 2
    while (key := normalize("NFC", candidate.casefold())) in used:
        candidate = f"{stem}-{suffix}{extension}"
        suffix += 1
    used.add(key)
    return candidate


def _reject_symlink(path: str, label: str) -> None:
    """Refuse to write into a path that is itself a symlink.

    Defense-in-depth: a pre-placed symlink at the export target would
    redirect writes to wherever it points (e.g., system directories).
    Mirrors the miner's input-side caution.
    """
    if os.path.islink(path):
        raise ValueError(
            f"refusing to export: {label} is a symbolic link ({path!r}). "
            f"Remove the symlink or choose a different output path."
        )


def _safe_open_for_write(path: str, mode: str, encoding: str = "utf-8"):
    """Open a file for writing, refusing to follow a symlink at the target path.

    On POSIX (O_NOFOLLOW available) the open itself fails with ELOOP if path is
    a symlink — closing the TOCTOU window between an islink check and the open.
    On platforms without O_NOFOLLOW (Windows), pre-checks ``os.path.islink``,
    which is narrower than no check at all.

    Writes with ``surrogateescape``: a stray source byte, held in drawer text
    as a lone surrogate, goes back out as the byte it was.
    """
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    if o_nofollow:
        flags = os.O_WRONLY | os.O_CREAT | o_nofollow
        flags |= os.O_APPEND if "a" in mode else os.O_TRUNC
        try:
            fd = os.open(path, flags, 0o600)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise ValueError(f"refusing to write: {path!r} is a symbolic link.") from None
            raise
        return os.fdopen(fd, mode, encoding=encoding, errors="surrogateescape")
    if os.path.islink(path):
        raise ValueError(f"refusing to write: {path!r} is a symbolic link.")
    return open(path, mode, encoding=encoding, errors="surrogateescape")


def export_palace(palace_path: str, output_dir: str) -> dict:
    """Export all palace drawers as markdown files organized by wing/room.

    Streams drawers in batches of 1000 and writes each wing/room file
    incrementally, keeping memory usage proportional to batch size rather
    than total palace size.

    Args:
        palace_path: Path to the ChromaDB palace directory.
        output_dir: Where to write the exported markdown tree.

    Returns:
        Stats dict: {"wings": N, "rooms": N, "drawers": N}
    """
    col = get_collection(palace_path)
    total = col.count()

    if total == 0:
        print("  Palace is empty -- nothing to export.")
        return {"wings": 0, "rooms": 0, "drawers": 0}

    _reject_symlink(output_dir, "output_dir")
    os.makedirs(output_dir, exist_ok=True)
    try:
        os.chmod(output_dir, 0o700)
    except (OSError, NotImplementedError):
        pass

    # Reuse the same assigned paths across every batch.
    wing_dirs: dict[str, str] = {}
    used_wing_names = {_INDEX_NAME}
    room_names: dict[tuple[str, str], str] = {}
    used_room_names: dict[str, set[str]] = defaultdict(set)
    # Track stats per wing: {wing: {room: count}}
    wing_stats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    total_drawers = 0

    print(f"  Streaming {total} drawers...")
    offset = 0
    while offset < total:
        batch = col.get(limit=1000, offset=offset, include=["documents", "metadatas"])
        if not batch["ids"]:
            break

        # Group this batch by wing/room so we do one file write per room per batch
        batch_grouped: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
        for doc_id, doc, meta in zip(batch["ids"], batch["documents"], batch["metadatas"]):
            if is_bookkeeping(meta, doc_id):
                continue
            wing = meta.get("wing", "unknown")
            room = meta.get("room", "general")
            batch_grouped[wing][room].append(
                {
                    "id": doc_id,
                    "content": doc,
                    "source": meta.get("source_file", ""),
                    "filed_at": meta.get("filed_at", ""),
                    "added_by": meta.get("added_by", ""),
                    "provenance": drawer_provenance(meta),
                }
            )

        # Write/append each room file
        for wing, rooms in batch_grouped.items():
            wing_dir = wing_dirs.get(wing)
            if wing_dir is None:
                safe_wing = _claim_export_name(wing, used_wing_names)
                wing_dir = os.path.join(output_dir, safe_wing)
                _reject_symlink(wing_dir, f"wing directory {safe_wing!r}")
                os.makedirs(wing_dir, exist_ok=True)
                try:
                    os.chmod(wing_dir, 0o700)
                except (OSError, NotImplementedError):
                    pass
                wing_dirs[wing] = wing_dir

            for room, drawers in rooms.items():
                key = (wing, room)
                file_name = room_names.get(key)
                is_new = file_name is None
                if file_name is None:
                    file_name = _claim_export_name(room, used_room_names[wing], extension=".md")
                    room_names[key] = file_name
                room_path = os.path.join(wing_dir, file_name)

                with _safe_open_for_write(room_path, "a" if not is_new else "w") as f:
                    if is_new:
                        f.write(f"# {wing} / {room}\n\n")

                    for drawer in drawers:
                        source = drawer["source"] or "unknown"
                        filed = drawer["filed_at"] or "unknown"
                        added_by = drawer["added_by"] or "unknown"

                        f.write(
                            f"## {drawer['id']}\n"
                            f"\n"
                            f"> {_quote_content(drawer['content'])}\n"
                            f"\n"
                            f"| Field | Value |\n"
                            f"|-------|-------|\n"
                            f"| Source | {source} |\n"
                            f"| Filed | {filed} |\n"
                            f"| Added by | {added_by} |\n"
                            f"{_provenance_rows(drawer['provenance'])}"
                            f"\n"
                            f"---\n\n"
                        )

                    wing_stats[wing][room] += len(drawers)
                    total_drawers += len(drawers)

        offset += len(batch["ids"])

    # Build and print stats
    index_rows = []
    for wing in sorted(wing_stats):
        rooms = wing_stats[wing]
        wing_drawer_count = sum(rooms.values())
        index_rows.append((wing, len(rooms), wing_drawer_count))
        print(f"  {wing}: {len(rooms)} rooms, {wing_drawer_count} drawers")

    # Write index.md
    today = datetime.now().strftime("%Y-%m-%d")
    index_lines = [
        f"# Palace Export — {today}\n",
        "",
        "| Wing | Rooms | Drawers |",
        "|------|-------|---------|",
    ]
    for wing, room_count, drawer_count in index_rows:
        link = quote(os.path.basename(wing_dirs[wing]), safe="")
        index_lines.append(f"| [{wing}]({link}/) | {room_count} | {drawer_count} |")
    index_lines.append("")

    index_path = os.path.join(output_dir, _INDEX_NAME)
    with _safe_open_for_write(index_path, "w") as f:
        f.write("\n".join(index_lines))

    stats = {
        "wings": len(wing_stats),
        "rooms": sum(r for _, r, _ in index_rows),
        "drawers": total_drawers,
    }
    print(
        f"\n  Exported {stats['drawers']} drawers across {stats['wings']} wings, {stats['rooms']} rooms"
    )
    print(f"  Output: {output_dir}")
    return stats


def _provenance_rows(provenance: dict) -> str:
    """Table rows for a drawer's provenance. The client name is untrusted text."""
    rows = f"| Trust | {provenance['trust']} |\n"
    if provenance["written_via"]:
        rows += f"| Written via | {provenance['written_via']} |\n"
    if provenance["client"]:
        client = provenance["client"].replace("\\", "\\\\").replace("|", "\\|")
        rows += f"| Client | {client} |\n"
    return rows


def _quote_content(text: str) -> str:
    """Format content for a markdown blockquote, handling multiline."""
    lines = text.rstrip("\n").split("\n")
    return "\n> ".join(lines)
