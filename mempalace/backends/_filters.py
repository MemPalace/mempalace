"""Chroma-style ``where`` / ``where_document`` evaluation shared by every backend.

Backends that cannot push a filter down to their engine evaluate it here, on
the decoded metadata of each candidate row. The semantics follow Chroma:

- a bare ``{"key": value}`` is equality;
- a missing key reads as ``None``, so ``$ne`` and ``$nin`` match rows that do
  not carry the key, and ``$eq`` / ``$in`` / range operators do not;
- booleans compare as ``0`` / ``1``, the way Chroma stores them;
- a range comparison between incomparable types (``"1" > 0``) is false, not
  an error;
- ``$and`` / ``$or`` take lists of clauses.

Translating a filter into an engine's own language (SQL, Qdrant, Milvus
expressions) stays in each backend, which knows what its engine can push down.
For a filter an engine cannot decide exactly, :func:`candidate_where` gives a
weaker one it can, so the server still leaves out most rows and the local
evaluation here decides the rest.
"""

import re
from typing import Any, Callable, Optional

from .base import UnsupportedFilterError

SUPPORTED_OPERATORS = frozenset(
    {"$eq", "$ne", "$in", "$nin", "$and", "$or", "$contains", "$gt", "$gte", "$lt", "$lte"}
)


def validate_where(where: Optional[dict]) -> None:
    """Raise ``UnsupportedFilterError`` for any unknown operator in ``where``.

    RFC 001 section 1.4: an unknown operator must never be dropped silently.
    """
    if not where:
        return
    stack = [where]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        for key, value in node.items():
            if key.startswith("$") and key not in SUPPORTED_OPERATORS:
                raise UnsupportedFilterError(f"operator {key!r} not supported")
            if isinstance(value, dict):
                stack.append(value)
            elif isinstance(value, list):
                stack.extend(item for item in value if isinstance(item, dict))


def _comparable(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    return value


def _compare(actual: Any, op: str, expected: Any) -> bool:
    actual = _comparable(actual)
    expected = _comparable(expected)
    if op == "$eq":
        return actual == expected
    if op == "$ne":
        return actual != expected
    if op == "$in":
        return actual in (expected or [])
    if op == "$nin":
        return actual not in (expected or [])
    if op == "$contains":
        return str(expected) in str(actual or "")
    try:
        if op == "$gt":
            return actual > expected
        if op == "$gte":
            return actual >= expected
        if op == "$lt":
            return actual < expected
        if op == "$lte":
            return actual <= expected
    except TypeError:
        return False
    raise UnsupportedFilterError(f"operator {op!r} not supported")


def matches_where(meta: dict, where: Optional[dict]) -> bool:
    """Whether a row's metadata satisfies ``where``."""
    if not where:
        return True
    if not isinstance(where, dict):
        return False
    for key, expected in where.items():
        if key == "$and":
            if not all(matches_where(meta, clause) for clause in expected or []):
                return False
            continue
        if key == "$or":
            if not any(matches_where(meta, clause) for clause in expected or []):
                return False
            continue
        if key.startswith("$"):
            raise UnsupportedFilterError(f"operator {key!r} not supported")
        actual = meta.get(key)
        if isinstance(expected, dict):
            for op, operand in expected.items():
                if not _compare(actual, op, operand):
                    return False
        elif actual != expected:
            return False
    return True


# A key any engine reads as one field name: Qdrant takes "a.b" as a path.
_PLAIN_KEY = re.compile(r"[A-Za-z0-9_-]+")
# Integers up to here survive an engine's conversion to a double.
_MAX_EXACT_NUMBER = 2**53


def _equals_any(key: str, values: Any, number_equals: Callable) -> Optional[dict]:
    """A clause every row whose ``key`` equals one of ``values`` satisfies."""
    if not isinstance(values, (list, tuple)) or not values or not _PLAIN_KEY.fullmatch(key):
        return None
    strings = [value for value in values if isinstance(value, str)]
    clauses = [{key: {"$in": strings}}] if strings else []
    for value in values:
        if isinstance(value, str):
            continue
        if not isinstance(value, (int, float)) or not abs(value) <= _MAX_EXACT_NUMBER:
            return None
        number = _comparable(value)
        clauses.append(number_equals(key, number))
        if number in (0, 1):
            clauses.append({key: bool(number)})
    return clauses[0] if len(clauses) == 1 else {"$or": clauses}


def candidate_where(where: Optional[dict], number_equals: Callable) -> Optional[dict]:
    """A weaker form of ``where`` made only of equalities, ``$and`` and ``$or``.

    Every row :func:`matches_where` accepts also satisfies the result, so an
    engine can use it to leave rows out. It can accept more, so the caller
    must still run :func:`matches_where` on what comes back. ``None`` means
    nothing can safely be left out.

    ``$and`` drops a part with no safe form; one such branch makes a whole
    ``$or`` unrestricted. ``$ne``, ``$nin``, ranges, ``$contains`` and ``None``
    have no safe form: engines differ from Python on missing keys, lists and
    mixed types. ``number_equals(key, number)`` is the engine's own clause for
    numeric equality; booleans are added here, since ``True == 1`` in Python
    but in no engine.
    """
    if not where or not isinstance(where, dict):
        return None
    parts = []
    for key, expected in where.items():
        if key == "$and":
            parts.extend(candidate_where(clause, number_equals) for clause in expected or [])
        elif key == "$or":
            branches = [candidate_where(clause, number_equals) for clause in expected or []]
            parts.append({"$or": branches} if branches and None not in branches else None)
        elif isinstance(expected, dict):
            for op, operand in expected.items():
                if op in ("$eq", "$in"):
                    values = [operand] if op == "$eq" else operand
                    parts.append(_equals_any(key, values, number_equals))
        else:
            parts.append(_equals_any(key, [expected], number_equals))
    parts = [part for part in parts if part is not None]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else {"$and": parts}


def matches_where_document(document: str, where_document: Optional[dict]) -> bool:
    """Whether a row's document satisfies ``where_document``."""
    if not where_document:
        return True
    if not isinstance(where_document, dict):
        return False
    for key, value in where_document.items():
        if key == "$contains":
            if str(value) not in document:
                return False
            continue
        if key == "$and":
            if not all(matches_where_document(document, clause) for clause in value or []):
                return False
            continue
        if key == "$or":
            if not any(matches_where_document(document, clause) for clause in value or []):
                return False
            continue
        raise UnsupportedFilterError(f"where_document operator {key!r} not supported")
    return True
