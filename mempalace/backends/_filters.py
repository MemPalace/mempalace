"""Chroma-style ``where`` / ``where_document`` evaluation shared by every backend.

Backends that cannot push a filter down to their engine evaluate it here, on
the decoded metadata of each candidate row. The semantics follow Chroma:

- a bare ``{"key": value}`` is equality;
- a missing key reads as ``None``, so ``$ne`` and ``$nin`` match rows that do
  not carry the key, and ``$eq`` / ``$in`` / range operators do not;
- values compare inside one type class only — ``bool``, number, and ``str``
  never compare equal to each other, so ``True != 1`` and ``0 != False``;
- a boolean never takes part in a range comparison, on either side
  (``{"flag": {"$gte": 0}}`` matches no boolean row);
- a float operand is truncated toward zero when the stored value is an
  ``int`` (not a ``bool``), so ``{"y": {"$gte": 2024.5}}`` matches a stored
  ``2024`` — ChromaDB 1.5.x compares it against the integer metadata column;
- a range comparison between incomparable types (``"1" > 0``) is false, not
  an error;
- ``$and`` / ``$or`` take lists of clauses.

Translating a filter into an engine's own language (SQL, Qdrant, Milvus
expressions) stays in each backend, which knows what its engine can push down.
"""

import math
from typing import Any, Optional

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


_RANGE_OPERATORS = ("$gt", "$gte", "$lt", "$lte")


def _kind(value: Any) -> str:
    """The type class ``value`` compares in: ``bool``, ``num``, ``str``, ``other``.

    ChromaDB keeps a boolean, an integer/float, and a string in separate
    metadata columns, so they never compare equal to one another — ``True``
    is not ``1`` and ``False`` is not ``0``. ``bool`` is checked first
    because it is a subclass of ``int``.
    """
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "num"
    if isinstance(value, str):
        return "str"
    return "other"


def _align(actual: Any, expected: Any) -> tuple:
    """Truncate a float operand toward zero when the stored value is an ``int``.

    ChromaDB 1.5.x compares a numeric operand against the stored integer
    metadata column after an ``i64`` conversion, so ``{"y": {"$gte": 2024.5}}``
    matches a stored ``2024`` — the fraction is dropped, not rounded. Booleans
    are excluded on both sides: they live in their own column and never take
    part in numeric comparison. Infinity and NaN have no integer form and are
    compared as they are.
    """
    if (
        isinstance(actual, int)
        and not isinstance(actual, bool)
        and isinstance(expected, float)
        and math.isfinite(expected)
    ):
        return actual, int(expected)
    return actual, expected


def _eq(actual: Any, expected: Any) -> bool:
    """Chroma equality: values match only within one type class (``True != 1``)."""
    if _kind(actual) != _kind(expected):
        return False
    actual, expected = _align(actual, expected)
    return actual == expected


def _compare(actual: Any, op: str, expected: Any) -> bool:
    if op == "$eq":
        return _eq(actual, expected)
    if op == "$ne":
        return not _eq(actual, expected)
    if op == "$in":
        return any(_eq(actual, item) for item in (expected or []))
    if op == "$nin":
        return not any(_eq(actual, item) for item in (expected or []))
    if op == "$contains":
        return str(expected) in str(actual or "")
    if op not in _RANGE_OPERATORS:
        raise UnsupportedFilterError(f"operator {op!r} not supported")
    # Range operators are numeric only, on both sides: a boolean stored value
    # or a boolean/string operand matches nothing rather than comparing.
    if _kind(actual) != "num" or _kind(expected) != "num":
        return False
    actual, expected = _align(actual, expected)
    try:
        if op == "$gt":
            return actual > expected
        if op == "$gte":
            return actual >= expected
        if op == "$lt":
            return actual < expected
        return actual <= expected
    except TypeError:
        return False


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
        elif not _eq(actual, expected):
            return False
    return True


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
