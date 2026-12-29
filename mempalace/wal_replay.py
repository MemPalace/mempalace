"""Find writes the write-ahead log never saw finish, and redo those it can.

:mod:`mempalace.wal` logs an intent before each write and an outcome after it.
An intent with no outcome is a write whose process died somewhere between the
two, so the write itself may or may not have landed. Each one is compared with
the palace instead of being redone on trust.

Knowledge-graph intents hold every argument and can be redone. Drawer and diary
text is redacted from the log, so those are only checked. Unfinished deletes are
reported and never redone: a drawer ID is derived from its content, so the same
ID may since have been filed again on purpose.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Optional

from . import wal
from .knowledge_graph import KnowledgeGraph, entity_id_for_name, scratch_copy

REDO = "redo"  # did not land; redone with apply
LANDED = "landed"  # already in the palace, only the outcome is missing
OUTDATED = "outdated"  # a later write decided the same fact
FAILED = "failed"  # the redo raised; still pending
LOST = "lost"  # did not land and its text is not in the log
REVIEW = "review"  # may be half done; the user has to decide
UNVERIFIED = "unverified"  # the drawer store could not be read

_KG_OPS = frozenset({"kg_add", "kg_invalidate", "kg_supersede"})
# Before entries had IDs, only these operations logged an outcome.
_LEGACY_PAIRED_OPS = frozenset({"add_drawer", "update_drawer", "kg_add", "kg_invalidate"})


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.expanduser(path)))


class _Log:
    """The WAL, paired up: intents in file order and outcomes by ``wal_id``."""

    def __init__(self):
        self.intents: list = []
        self.outcomes: dict = {}
        self.unreadable = 0
        legacy: dict = {}
        for entry in wal.read_entries():
            if entry is None:
                self.unreadable += 1
                continue
            operation = entry.get("operation")
            wal_id = entry.get("wal_id")
            is_intent = isinstance(entry.get("params"), dict)
            if wal_id is None:
                # Line order is all there is. An outcome closes the newest open
                # intent: after a crash, the older one is the orphan.
                if operation not in _LEGACY_PAIRED_OPS:
                    continue
                if is_intent and entry.get("result") is None:
                    legacy[operation] = legacy.get(operation, 0) + 1
                elif not is_intent and legacy.get(operation):
                    legacy[operation] -= 1
            elif is_intent:
                self.intents.append(entry)
                if entry.get("result") is not None:
                    self.outcomes[wal_id] = entry["result"]
            else:
                self.outcomes[wal_id] = entry.get("result")
        self.legacy = sum(legacy.values())

    def succeeded(self, intent: dict) -> bool:
        outcome = self.outcomes.get(intent["wal_id"])
        return isinstance(outcome, dict) and outcome.get("success") is True


def _facts(intent: dict) -> set:
    """The subject/predicate/object keys a knowledge-graph intent changes."""
    p = intent["params"]
    keys = ("old_object", "new_object") if intent["operation"] == "kg_supersede" else ("object",)
    subject = entity_id_for_name(p["subject"])
    predicate = p["predicate"].lower().replace(" ", "_")
    return {(subject, predicate, entity_id_for_name(p[key])) for key in keys}


class _GraphReplay:
    """Decide and redo knowledge-graph intents against one graph, in log order."""

    def __init__(self, kg: KnowledgeGraph, later_writes):
        self._kg = kg
        self._later_writes = later_writes
        self._redone_ids: set = set()

    def run(self, intent: dict) -> tuple:
        p = intent["params"]
        operation = intent["operation"]
        if any(_facts(intent) & _facts(later) for later in self._later_writes(intent)):
            return OUTDATED, "a later write covers the same fact"
        if operation == "kg_add":
            if self._add_landed(intent, p):
                return LANDED, ""
            triple_id = self._kg.add_triple(
                p["subject"],
                p["predicate"],
                p["object"],
                **{
                    key: p.get(key)
                    for key in (
                        "valid_from",
                        "valid_to",
                        "source_closet",
                        "source_file",
                        "source_drawer_id",
                    )
                },
            )
            self._redone_ids.add(triple_id)
            return REDO, ""

        old = p["object"] if operation == "kg_invalidate" else p["old_object"]
        old_open = self._open_rows(p, old)
        if any(self._created_after(row, intent) for row in old_open):
            return OUTDATED, "the fact was added again after this write"
        if operation == "kg_invalidate":
            if not old_open:
                return LANDED, "no open fact matches"
            self._kg.invalidate(p["subject"], p["predicate"], old, ended=p.get("ended"))
            return REDO, ""

        if self._created_since(p, p["new_object"], intent) or (
            not old_open and self._open_rows(p, p["new_object"])
        ):
            return LANDED, ""
        # Without an explicit time the fact changed when it was asked for,
        # not when it is replayed.
        at = p.get("at") or datetime.fromisoformat(intent["timestamp"]).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        triple_id = self._kg.supersede(p["subject"], p["predicate"], old, p["new_object"], at=at)
        self._redone_ids.add(triple_id)
        return REDO, ""

    def _open_rows(self, p: dict, obj: str) -> list:
        rows = self._kg.fact_rows(p["subject"], p["predicate"], obj)
        return [row for row in rows if row["valid_to"] is None]

    def _created_since(self, p: dict, obj: str, intent: dict) -> bool:
        """Whether a row for this fact was created at or after the intent."""
        # The graph stores whole seconds, so the intent is cut to them as well.
        second = intent["timestamp"][:19].replace("T", " ")
        return any(
            (row["extracted_at"] or "") >= second
            for row in self._kg.fact_rows(p["subject"], p["predicate"], obj)
        )

    def _created_after(self, row: dict, intent: dict) -> bool:
        # Strictly after: a fact added and ended within one second is common.
        second = intent["timestamp"][:19].replace("T", " ")
        return row["id"] not in self._redone_ids and (row["extracted_at"] or "") > second

    def _add_landed(self, intent: dict, p: dict) -> bool:
        if self._created_since(p, p["object"], intent):
            return True
        # Adding a fact that is already open only fills in what it lacks.
        fields = ("valid_from", "source_closet", "source_file", "source_drawer_id")
        return not p.get("valid_to") and any(
            all(p.get(field) is None or row[field] is not None for field in fields)
            for row in self._open_rows(p, p["object"])
        )


def _drawers_exist(col, logical_ids) -> bool:
    """Whether any of these drawers is stored, whole or as chunks."""
    ids = [row for i in logical_ids for row in (i, f"{i}_chunk_000000")]
    return bool(col.get(ids=ids, include=[])["ids"])


def _check_drawer_write(intent: dict, col, later_writes) -> tuple:
    p = intent["params"]
    operation = intent["operation"]
    if operation in ("add_drawer", "diary_write"):
        drawer_id = p["drawer_id"] if operation == "add_drawer" else p["entry_id"]
        if _drawers_exist(col, [drawer_id]):
            return LANDED, ""
        if any(
            later["operation"] == "delete_drawer" and later["params"].get("drawer_id") == drawer_id
            for later in later_writes(intent)
        ):
            return LANDED, "deleted since"
        return LOST, "its text is not in the log; file it again from the source"
    if operation == "delete_drawer":
        if not _drawers_exist(col, [p["drawer_id"], *p.get("deleted_ids", [])]):
            return LANDED, ""
        return REVIEW, "the drawer is still stored; delete it again if you still want that"
    if operation == "delete_by_source":
        if not col.get(where={"source_file": p["source_file"]}, limit=1, include=[])["ids"]:
            return LANDED, ""
        return REVIEW, "drawers from this source are still stored; delete it again if needed"
    if operation == "update_drawer":
        return REVIEW, "compare the drawer with the change you wanted"
    return REVIEW, "replay does not know this operation"


def _open_drawers(palace_path: str) -> tuple:
    from .palace import get_collection

    try:
        return get_collection(palace_path, create=False, read_only=True), ""
    except Exception as exc:  # noqa: BLE001 - reported per write, the graph can still be replayed
        return None, f"could not open the drawers: {exc}"


def _subject(intent: dict) -> str:
    p = intent["params"]
    if intent["operation"] == "kg_supersede":
        obj = f"{p.get('old_object')} -> {p.get('new_object')}"
        return f"{p.get('subject')} | {p.get('predicate')} | {obj}"
    if intent["operation"] in _KG_OPS:
        return f"{p.get('subject')} | {p.get('predicate')} | {p.get('object')}"
    return str(p.get("drawer_id") or p.get("entry_id") or p.get("source_file") or "")


def _settle(intent: dict, state: str) -> None:
    """Record the outcome, so the write is not pending on the next run."""
    if state == OUTDATED:
        result = {"success": False, "error": "not replayed: a later write covers the same fact"}
    else:
        result = {"success": True}
    wal._wal_result(intent["operation"], {**result, "replay": state}, intent["wal_id"])


def replay(palace_path: str, kg_path: str, apply: bool = False) -> dict:
    """Check every interrupted write of one palace; with ``apply``, redo what can be.

    Without ``apply`` the graph writes run on an in-memory copy, so the report
    is what a real run would do and neither the palace nor the log changes.
    With it, the caller must hold the palace writer lock. Running it twice is
    safe: a settled write is not looked at again, and one interrupted before it
    was settled is found in place.
    """
    log = _Log()
    palace_target, kg_target = _norm(palace_path), _norm(kg_path)

    def is_ours(intent: dict) -> bool:
        target = intent.get("target")
        expected = kg_target if intent["operation"] in _KG_OPS else palace_target
        return isinstance(target, str) and _norm(target) == expected

    ours = [intent for intent in log.intents if is_ours(intent)]
    position = {intent["wal_id"]: index for index, intent in enumerate(ours)}
    graph_done = [i for i in ours if i["operation"] in _KG_OPS and log.succeeded(i)]
    drawers_done = [i for i in ours if i["operation"] not in _KG_OPS and log.succeeded(i)]

    def later(done: list):
        return lambda intent: (
            other for other in done if position[other["wal_id"]] > position[intent["wal_id"]]
        )

    pending = [intent for intent in ours if intent["wal_id"] not in log.outcomes]
    writes = []
    graph: Optional[_GraphReplay] = None
    kg: Optional[KnowledgeGraph] = None
    col, col_error = None, ""
    if any(intent["operation"] not in _KG_OPS for intent in pending):
        col, col_error = _open_drawers(palace_path)
    try:
        for intent in pending:
            try:
                if intent["operation"] in _KG_OPS:
                    if graph is None:
                        kg = KnowledgeGraph(db_path=kg_path) if apply else scratch_copy(kg_path)
                        graph = _GraphReplay(kg, later(graph_done))
                    state, detail = graph.run(intent)
                elif col is None:
                    state, detail = UNVERIFIED, col_error
                else:
                    state, detail = _check_drawer_write(intent, col, later(drawers_done))
            except Exception as exc:  # noqa: BLE001 - one bad entry must not stop the rest
                state, detail = FAILED, str(exc) or type(exc).__name__
            if apply and state in (REDO, LANDED, OUTDATED):
                _settle(intent, state)
            writes.append(
                {
                    "wal_id": intent["wal_id"],
                    "timestamp": intent["timestamp"],
                    "operation": intent["operation"],
                    "subject": _subject(intent),
                    "state": state,
                    "detail": detail,
                }
            )
    finally:
        if kg is not None:
            kg.close()

    return {
        "palace": palace_path,
        "applied": apply,
        "writes": writes,
        "other_target": sum(
            1
            for intent in log.intents
            if intent["wal_id"] not in log.outcomes and not is_ours(intent)
        ),
        "legacy": log.legacy,
        "unreadable": log.unreadable,
    }
