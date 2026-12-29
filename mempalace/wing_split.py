"""Split a machine-level transcript wing into one wing per source project.

``mempalace mine <convo-dir> --mode convos`` without ``--wing`` files every
session under one wing named after the export (``claude_conversations``,
``codex_conversations_windows``). On a real palace that wing is hundreds of
projects: the maintainers' own held 846 Claude Code project directories in
one wing, so no room set could mean anything and a wing-scoped search
returned everything. This module re-keys those drawers by the project the
transcript came from.

Two steps, like ``rooms``:

* **plan** — group the wing's drawers by *project key* (the encoded project
  directory in a Claude Code transcript path, or the ``cwd`` recorded in a
  Codex rollout when the file is readable), resolve each key to a target
  wing (the project's own wing as the save hooks name it, so a session in a
  linked git worktree goes to its main checkout; an existing wing whose name
  the key ends with; else a derived name) and write ``<palace>/wings/split-<wing>.json`` for review.
* **apply** — rewrite ``wing`` metadata for every drawer in the plan, in
  batches, under the palace lock. Content and room never change. Hallway
  records of the split wing are dropped because they are keyed by wing and
  the next mine rebuilds them per target wing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from typing import Iterable, Optional

from .config import MempalaceConfig, normalize_wing_name, sanitize_name
from .fsio import atomic_write_json, atomic_write_text
from .maintenance_paths import wing_artifact_path
from .timeutil import utc_now_iso

SPLIT_SCHEMA_VERSION = 1
_PAGE_SIZE = 2000
_UPDATE_BATCH = 500

_CLAUDE_PROJECTS_RE = re.compile(r"[/\\]\.claude[/\\]projects[/\\]([^/\\]+)[/\\]")
_CODEX_SESSIONS_RE = re.compile(r"[/\\]\.codex[/\\]sessions[/\\]")
# Path segments after which the project name starts when no existing wing
# matches: ``-Users-me-dev-acme-app`` → ``acme-app``.
_ROOT_MARKERS = ("dev", "projects", "claude-projects", "src", "repos", "code", "work")


# ── project keys ─────────────────────────────────────────────────────────────


def _codex_cwd(path: str) -> Optional[str]:
    """``cwd`` from a Codex rollout's first lines, or ``None`` when unreadable."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for _ in range(3):
                line = f.readline()
                if not line:
                    break
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = obj.get("payload") if isinstance(obj, dict) else None
                for holder in (obj, payload):
                    if isinstance(holder, dict) and isinstance(holder.get("cwd"), str):
                        return holder["cwd"]
    except OSError:
        return None
    return None


def project_key(source_file: Optional[str]) -> Optional[str]:
    """The project identifier a transcript path carries, or ``None``.

    Claude Code encodes the working directory in the path
    (``.claude/projects/-Users-me-dev-mempalace/<session>.jsonl``,
    subagent transcripts nest below it); the encoded segment is the key.
    Codex rollouts carry no project in the path; the key is the basename of
    the ``cwd`` in the file when the file is on this machine.
    """
    if not source_file:
        return None
    match = _CLAUDE_PROJECTS_RE.search(source_file)
    if match:
        return match.group(1)
    if _CODEX_SESSIONS_RE.search(source_file):
        cwd = _codex_cwd(source_file)
        if cwd:
            base = cwd.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            return base or None
    return None


def _wing_variants(wing: str) -> set[str]:
    norm = normalize_wing_name(wing)
    return {norm, norm.replace("_", "-")}


def resolve_target(key: str, existing_wings: Iterable[str]) -> tuple[str, str]:
    """``(target_wing, how)`` for a project key.

    ``how`` is ``"existing"`` when the key ends with an existing wing's name
    at a segment boundary (longest match wins: ``p--acme-portal`` →
    ``portal``, ``P--org-invoices`` → ``invoices``), otherwise ``"derived"``
    with a name taken from the key after the last root marker
    (``-Users-me-dev-acme-app`` → ``acme_app``) or, without one,
    after the leading drive and user segments.
    """
    lowered = key.lower().strip("-")
    # A worktree belongs to the project it was branched from: Claude Code's
    # ``<project>--claude-worktrees-<agent>`` and a ``<project>/.worktrees/<wt>``
    # checkout (``<project>--worktrees-<wt>``), as the hooks file them.
    for worktree_marker in ("-claude-worktrees-", "--worktrees-"):
        marker = key.lower().find(worktree_marker)
        if marker > 0:
            return resolve_target(key[:marker].rstrip("-"), existing_wings)
    # A Codex worktree (``-Users-x--codex-worktrees-<id>-<project>``) names
    # the project after the worktree id.
    codex = re.search(r"-codex-worktrees-[0-9a-f]+-(.+)$", lowered)
    if codex:
        return resolve_target(codex.group(1), existing_wings)
    best: Optional[str] = None
    for wing in existing_wings:
        for variant in _wing_variants(wing):
            if not variant:
                continue
            if lowered == variant or lowered.endswith("-" + variant):
                if best is None or len(variant) > len(normalize_wing_name(best)):
                    best = wing
    if best is not None:
        return best, "existing"

    # Drop a Windows drive prefix (``p--``, ``C--``) and split on the encoder's
    # separator; a real hyphen inside a directory name is indistinguishable
    # from a separator, so the tail is kept whole after the last root marker.
    body = re.sub(r"^[a-zA-Z]--", "", key.strip("-"))
    segments = [s for s in body.split("-") if s]
    tail = segments
    for i in range(len(segments) - 1, -1, -1):
        if segments[i].lower() in _ROOT_MARKERS:
            tail = segments[i + 1 :]
            break
    else:
        if len(segments) > 2 and segments[0].lower() in {"users", "home"}:
            tail = segments[2:]
    name = normalize_wing_name("_".join(tail)) or normalize_wing_name(body)
    return name, "derived"


def _encoded_dir(path: str) -> str:
    """``path`` as Claude Code spells it in a ``.claude/projects`` folder name."""
    return re.sub(r"[^A-Za-z0-9]", "-", path)


def _recorded_project(key: str, source_files: Iterable[str]) -> Optional[tuple[str, str]]:
    """``(project directory, hook wing)`` the transcripts behind ``key`` agree on.

    The key alone cannot tell a linked git worktree from a project, nor a
    hyphen from a path separator. The transcripts record the real working
    directory, and the save hooks already know which project that is, so ask
    them. Only a directory the key spells counts: a subagent transcript may
    record a subfolder instead. ``None`` when no transcript is readable, or
    when they name different projects (two repositories can each have a
    worktree called ``dev``, and a Codex key is only that last segment).
    """
    from .hooks_cli import _cwd_from_jsonl, _project_wing, _recorded_cwd

    found: Optional[tuple[str, str]] = None
    seen: set[str] = set()
    for source_file in sorted(source_files):
        cwd = _recorded_cwd(source_file)
        if not cwd or cwd in seen:
            continue
        seen.add(cwd)
        if key.lower() not in (_encoded_dir(cwd).lower(), cwd.rsplit("/", 1)[-1].lower()):
            continue
        project = (_cwd_from_jsonl(source_file) or cwd, _project_wing(source_file))
        if found is not None and found != project:
            return None
        found = project
    return found


def resolve_project(
    key: str, source_files: Iterable[str], existing_wings: Iterable[str]
) -> tuple[str, str]:
    """``(target_wing, how)`` for a project key and the transcripts filed under it.

    Prefers the wing the save hooks file the project into, so a split and the
    next session agree. If that wing does not exist yet, an existing wing the
    project directory ends with still wins, as in :func:`resolve_target`.
    Falls back to :func:`resolve_target` on the key when the transcripts are
    gone or disagree.
    """
    existing = sorted(existing_wings)
    recorded = _recorded_project(key, source_files)
    if recorded is None:
        return resolve_target(key, existing)
    directory, hook_wing = recorded
    if hook_wing in existing:
        return hook_wing, "existing"
    for wing in existing:
        if normalize_wing_name(wing) == hook_wing:
            return wing, "existing"
    target, how = resolve_target(_encoded_dir(directory), existing)
    return (target, how) if how == "existing" else (hook_wing, "derived")


# ── plan ─────────────────────────────────────────────────────────────────────


def _iter_wing_rows(col, wing: str):
    offset = 0
    while True:
        batch = col.get(
            where={"wing": wing}, limit=_PAGE_SIZE, offset=offset, include=["metadatas"]
        )
        ids = list(batch.get("ids") or [])
        if not ids:
            return
        metas = batch.get("metadatas") or [None] * len(ids)
        for row_id, meta in zip(ids, metas):
            meta = meta or {}
            if meta.get("wing") == wing:
                yield row_id, meta
        offset += len(ids)
        if len(ids) < _PAGE_SIZE:
            return


def plan_split(col, wing: str, existing_wings: Iterable[str]) -> dict:
    """Group the wing's drawers by project key and resolve targets.

    Returns ``{"wing", "planned_at", "projects": {key: {"target", "how",
    "drawers"}}, "unresolved": n}``; drawers whose path carries no project
    stay where they are and are only counted. Transcripts are read here only:
    ``apply_split`` follows the saved targets, so a worktree removed between
    the two steps does not change where its drawers go.
    """
    existing = [w for w in existing_wings if w != wing]
    counts: dict[str, int] = defaultdict(int)
    sources: dict[str, set[str]] = defaultdict(set)
    unresolved = 0
    for _, meta in _iter_wing_rows(col, wing):
        key = project_key(meta.get("source_file"))
        if key is None:
            unresolved += 1
            continue
        counts[key] += 1
        sources[key].add(meta["source_file"])
    projects = {}
    for key in sorted(counts, key=lambda k: -counts[k]):
        target, how = resolve_project(key, sources[key], existing)
        projects[key] = {"target": target, "how": how, "drawers": counts[key]}
    return {
        "schema_version": SPLIT_SCHEMA_VERSION,
        "wing": wing,
        "planned_at": utc_now_iso(),
        "projects": projects,
        "unresolved": unresolved,
    }


def split_plan_path(config: MempalaceConfig, wing: str) -> str:
    return wing_artifact_path(config, wing, "split", ".json")


def save_split_plan(config: MempalaceConfig, plan: dict) -> str:
    path = split_plan_path(config, plan["wing"])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_json(path, plan, private=False, follow_symlinks=False)
    return path


def load_split_plan(config: MempalaceConfig, wing: str) -> dict:
    with open(split_plan_path(config, wing), encoding="utf-8") as f:
        plan = json.load(f)
    if not isinstance(plan, dict):
        raise ValueError("split plan is not an object")
    # ``apply_split`` re-keys the wing the plan names, so a copied or edited
    # file naming another wing would move the wrong drawers.
    if str(plan.get("wing") or "") != wing:
        raise ValueError(
            f"plan is for wing {plan.get('wing')!r}, not {wing!r}; re-run without --yes"
        )
    projects = plan.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise ValueError("split plan has no projects")
    for key, entry in projects.items():
        target = entry.get("target") if isinstance(entry, dict) else None
        if not target:
            raise ValueError(f"project {key!r} has no target wing")
        entry["target"] = sanitize_name(str(target), "wing")
    return plan


def plan_targets(plan: dict) -> dict[str, int]:
    """``{target_wing: drawers}`` the plan would produce."""
    out: dict[str, int] = defaultdict(int)
    for entry in plan["projects"].values():
        out[entry["target"]] += int(entry.get("drawers") or 0)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]))


# ── apply ────────────────────────────────────────────────────────────────────


def _rekey_collection(col, wing: str, targets: dict[str, str], stamp: str, progress=None):
    """Move every record of ``wing`` whose source file maps to a target.

    Returns ``(moved, per_target, skipped)``. Ids are materialized first:
    rewriting ``wing`` while paging a wing-scoped query would shift the pages
    under the cursor.
    """
    per_target: dict[str, int] = defaultdict(int)
    moved = skipped = 0
    batch_ids: list[str] = []
    batch_metas: list[dict] = []

    def flush():
        nonlocal moved
        if not batch_ids:
            return
        col.update(ids=list(batch_ids), metadatas=list(batch_metas))
        moved += len(batch_ids)
        batch_ids.clear()
        batch_metas.clear()
        if progress:
            progress(moved)

    rows = [(row_id, meta.get("source_file")) for row_id, meta in _iter_wing_rows(col, wing)]
    for row_id, source_file in rows:
        target = targets.get(project_key(source_file) or "")
        if not target or target == wing:
            skipped += 1
            continue
        batch_ids.append(row_id)
        batch_metas.append({"wing": target, "last_modified": stamp})
        per_target[target] += 1
        if len(batch_ids) >= _UPDATE_BATCH:
            flush()
    flush()
    return moved, per_target, skipped


def split_pending_path(config: MempalaceConfig, wing: str) -> str:
    """Marker that a split of ``wing`` started and has not finished every phase."""
    return wing_artifact_path(config, wing, "split", ".pending")


def split_plan_fingerprint(plan: dict) -> str:
    """Digest of the wing and each project's target — the decisions apply_split follows."""
    targets = {str(key): str(entry["target"]) for key, entry in sorted(plan["projects"].items())}
    payload = json.dumps(
        {"wing": str(plan["wing"]), "targets": targets},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_split_pending(config: MempalaceConfig, wing: str, plan: dict) -> str:
    """Record that a split started, pinning the plan targets being applied."""
    path = split_pending_path(config, wing)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "started_at": utc_now_iso(),
        "plan_sha256": split_plan_fingerprint(plan),
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, text, private=False, follow_symlinks=False)
    return path


def assert_split_pending_matches_plan(config: MempalaceConfig, wing: str, plan: dict) -> None:
    """Refuse a retry whose saved plan targets no longer match the pinned split."""
    path = split_pending_path(config, wing)
    with open(path, encoding="utf-8") as f:
        raw = f.read().strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    pinned = data.get("plan_sha256") if isinstance(data, dict) else None
    current = split_plan_fingerprint(plan)
    if not pinned or pinned != current:
        raise ValueError(
            f"split plan for {wing!r} changed since this split started "
            f"(pinned {pinned or 'missing'}, current {current}); "
            "restore the original plan targets before re-running --yes, "
            "or remove the pending marker only after deciding how to finish"
        )


def apply_split(
    col,
    plan: dict,
    config: Optional[MempalaceConfig] = None,
    progress=None,
    closets_col=None,
    resuming: bool = False,
) -> dict:
    """Rewrite ``wing`` for every drawer whose project key is in the plan.

    Returns ``{"moved", "per_target", "skipped", "closets_moved",
    "hallways_dropped"}``. Drawers whose key is missing from the plan (or
    resolves back to the source wing) are skipped. ``closets_col`` — the AAAK
    index layer, keyed by the same ``source_file`` and filtered by the same
    ``wing`` at search time — is re-keyed by the same rule, so a wing-scoped
    search keeps its index boosts after the split. Hallway records for the
    source wing are dropped since they are keyed by wing; rebuild them with
    ``mempalace hallways --rebuild`` or the next mine.

    Interruption: rows move in batches, each batch one backend write, and a
    row is only ever wholly in its old wing or wholly in its new one. The
    loop reads the rows *currently* in the source wing, so running the same
    plan again after a crash or Ctrl-C moves exactly the remainder (drawers,
    then closets, then the hallway drop). ``resuming`` says a previous run
    started and did not finish: the hallway drop then runs even if no drawer
    is left to move, because the crash may have come after the drawer phase.
    A completed split re-run without ``resuming`` changes nothing. Nothing
    is deleted and no content is rewritten at any point.
    """
    wing = plan["wing"]
    targets = {key: entry["target"] for key, entry in plan["projects"].items()}
    stamp = utc_now_iso()
    moved, per_target, skipped = _rekey_collection(col, wing, targets, stamp, progress)
    closets_moved = 0
    if closets_col is not None:
        closets_moved, _, _ = _rekey_collection(closets_col, wing, targets, stamp)

    hallways_dropped = 0
    if moved or resuming:
        from .hallways import drop_wing_hallways

        # drop_wing_hallways takes the hallway lock: the palace lock this
        # command holds does not serialize with a concurrent
        # `hallways --rebuild` or `--prune-spellings`, which take only that one.
        hallways_dropped = drop_wing_hallways(wing, config)

    return {
        "moved": moved,
        "per_target": dict(sorted(per_target.items(), key=lambda kv: -kv[1])),
        "skipped": skipped,
        "closets_moved": closets_moved,
        "hallways_dropped": hallways_dropped,
    }
