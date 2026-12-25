"""``$or`` reads on Qdrant and pgvector: narrowed by the server, decided locally.

A filter the engine cannot decide exactly is still sent as a weaker native
filter, so the server does not return every row. The weaker filter may keep
extra rows (the local re-check drops them) but must never lose a match.

The two evaluators below model the servers' documented semantics where they
are stricter than Python: Qdrant's keyword/integer/bool match never equates
``1``, ``1.0`` and ``true``, and JSONB containment never equates ``1`` and
``true``. Both reject a request the real server would reject.
"""

import json
import random
import re

import pytest
from test_pgvector_backend import _collection as _pg_collection, fake_pgvector  # noqa: F401
from test_qdrant_backend import (
    _collection as _qdrant_collection,
    _fake_match_filter,
    fake_qdrant,  # noqa: F401
)

from mempalace.backends import pgvector, qdrant
from mempalace.backends._filters import matches_where
from mempalace.mcp_server import _bulk_drawer_records, _logical_chunk_group
from mempalace.metadata_types import BOOKKEEPING_WHERE
from mempalace.stored_text import encode_record

NUL_ROOM = "nul\x00room"


def _qdrant_scalar_match(actual, value):
    assert isinstance(value, (str, int)), f"Qdrant rejects match value {value!r}"
    values = actual if isinstance(actual, list) else [actual]
    return any(type(item) is type(value) and item == value for item in values)


def _qdrant_accepts(meta, node):
    """Evaluate a Qdrant filter over ``payload.metadata`` the way Qdrant does."""
    if "key" not in node:
        assert node and set(node) <= {"must", "should", "must_not"}
        return (
            all(_qdrant_accepts(meta, child) for child in node.get("must", []))
            and not any(_qdrant_accepts(meta, child) for child in node.get("must_not", []))
            and ("should" not in node or any(_qdrant_accepts(meta, c) for c in node["should"]))
        )
    path = node["key"].split(".")
    assert path[0] == "metadata" and len(path) == 2, "a dotted key addresses a nested payload"
    actual = meta.get(path[1])
    if "range" in node:
        ops = {
            "gt": lambda a, b: a > b,
            "gte": lambda a, b: a >= b,
            "lt": lambda a, b: a < b,
            "lte": lambda a, b: a <= b,
        }
        assert all(type(bound) in (int, float) for bound in node["range"].values())
        values = actual if isinstance(actual, list) else [actual]
        return any(
            type(item) in (int, float)
            and all(ops[op](item, bound) for op, bound in node["range"].items())
            for item in values
        )
    if "any" in node["match"]:
        assert len({type(value) for value in node["match"]["any"]}) == 1
        return any(_qdrant_scalar_match(actual, value) for value in node["match"]["any"])
    return _qdrant_scalar_match(actual, node["match"]["value"])


def _jsonb_contains(meta, wanted):
    """``metadata @> wanted`` for the one-key scalar objects ``_field_sql`` binds."""
    ((key, value),) = json.loads(wanted).items()
    assert not isinstance(value, (dict, list))
    if key not in meta:
        return False
    actual = meta[key]
    # Below the top level an array does not contain a bare scalar, so a list
    # never equals one here either.
    return isinstance(actual, bool) == isinstance(value, bool) and actual == value


def _pg_accepts(meta, sql, params):
    """Evaluate the predicate text ``_where_to_sql`` built, in binding order."""
    remaining = iter(params)
    expression = re.sub(
        r"metadata @> %s::jsonb",
        lambda _match: str(_jsonb_contains(meta, next(remaining))),
        sql,
    )
    assert next(remaining, None) is None, "placeholders and params must pair up"
    tokens = {"AND": "and", "OR": "or", "NOT": "not", "TRUE": "True", "FALSE": "False"}
    expression = re.sub(r"\b[A-Z]+\b", lambda match: tokens[match.group()], expression)
    assert re.fullmatch(r"(?:True|False|and|or|not|[() ])+", expression), expression
    return eval(expression, {"__builtins__": {}})  # only the tokens checked above


VALUES = ["a", "b", "", "1", NUL_ROOM, 0, 1, 2, 1.0, 0.5, True, False, None]
KEYS = ["wing", "room", "n", "dotted.key"]


def _random_where(rng, depth=0):
    roll = rng.random()
    if depth < 3 and roll < 0.45:
        clauses = [_random_where(rng, depth + 1) for _ in range(rng.randint(0, 3))]
        return {rng.choice(["$or", "$or", "$and"]): clauses}
    where = {}
    for key in rng.sample(KEYS, rng.randint(1, 2)):
        op = rng.choice([None, "$eq", "$in", "$in", "$ne", "$nin", "$gt", "$lte", "$contains"])
        if op is None:
            where[key] = rng.choice(VALUES)
        elif op in ("$in", "$nin"):
            where[key] = {op: rng.sample(VALUES, rng.randint(0, 3))}
        else:
            where[key] = {op: rng.choice(VALUES)}
    return where


def _random_meta(rng):
    meta = {key: rng.choice(VALUES) for key in KEYS if rng.random() < 0.7}
    if rng.random() < 0.1:
        meta["wing"] = ["a", "b"]
    return meta


def test_pushed_filter_never_loses_a_local_match():
    rng = random.Random(1876)
    pushed = {"qdrant": 0, "pgvector": 0}
    for _ in range(4000):
        where = _random_where(rng)
        q_filter = qdrant._qdrant_filter(qdrant._candidate_where(where))
        pg_where = pgvector._candidate_where(where)
        params: list = []
        pg_sql = pgvector._where_to_sql(pg_where, params)
        pushed["qdrant"] += q_filter is not None
        pushed["pgvector"] += pg_where is not None
        for _ in range(12):
            meta = _random_meta(rng)
            if not matches_where(meta, where):
                continue
            stored = encode_record("", meta)[1]
            if q_filter is not None:
                assert _qdrant_accepts(stored, q_filter), (where, meta, q_filter)
            assert _pg_accepts(stored, pg_sql, params), (where, meta, pg_sql, params)
    assert min(pushed.values()) > 1000, pushed


@pytest.mark.parametrize(
    "where",
    [
        {"$or": [{"wing": "a"}, {"wing": "b"}]},
        {"$or": [{"wing": {"$in": ["a", "b"]}}, {"room": NUL_ROOM}]},
        {"$and": [{"wing": "a"}, {"$or": [{"room": "r"}, {"$and": [{"room": "s"}, {"n": 1}]}]}]},
        BOOKKEEPING_WHERE,
    ],
)
def test_or_of_equalities_is_translated_exactly(where):
    """Scalar equality is exact on both engines, so nothing extra is read."""
    rng = random.Random(3)
    q_filter = qdrant._qdrant_filter(qdrant._candidate_where(where))
    params: list = []
    pg_sql = pgvector._where_to_sql(pgvector._candidate_where(where), params)
    for _ in range(500):
        meta = {
            "wing": rng.choice(["a", "b", "c", None]),
            "room": rng.choice(["r", "s", NUL_ROOM, "nul"]),
            "n": rng.choice([0, 1, 1.0, True, "1"]),
            "ingest_mode": rng.choice(["registry", "project"]),
            "is_sentinel": rng.choice([True, False, 1, 0, "true", None]),
        }
        meta = {key: value for key, value in meta.items() if rng.random() < 0.8}
        stored = encode_record("", meta)[1]
        expected = matches_where(meta, where)
        assert _qdrant_accepts(stored, q_filter) is expected, (meta, q_filter)
        assert _pg_accepts(stored, pg_sql, params) is expected, (meta, pg_sql, params)


@pytest.mark.parametrize(
    "where",
    [
        None,
        {},
        {"$or": []},
        {"$or": [{"wing": "a"}, {}]},
        {"$or": [{"wing": "a"}, {"room": {"$ne": "x"}}]},
        {"$or": [{"wing": "a"}, {"room": {"$contains": "x"}}]},
        {"$or": [{"wing": "a"}, {"room": None}]},
        {"$or": [{"wing": "a"}, {"dotted.key": "x"}]},
        {"wing": {"$in": "substring"}},
        {"n": 2**60},
        {"n": float("nan")},
    ],
)
def test_filter_without_a_safe_weaker_form_is_not_pushed(where):
    assert qdrant._candidate_where(where) is None
    assert pgvector._candidate_where(where) is None


def _fill(col, plain=50):
    ids = [f"plain-{i}" for i in range(plain)] + ["L::0", "L::1", "M::0", "reg", "sent"]
    metas = [{"wing": "w", "chunk_index": 0} for _ in range(plain)] + [
        {"wing": "w", "parent_drawer_id": "L", "chunk_index": 0},
        {"wing": "w", "parent_drawer_id": "L", "parent_entry_id": "L", "chunk_index": 1},
        {"wing": "w", "parent_entry_id": "M", "chunk_index": 0},
        {"wing": "w", "ingest_mode": "registry"},
        {"wing": "w", "is_sentinel": True},
    ]
    documents = [f"needle {doc_id} " for doc_id in ids]
    col.upsert(ids=ids, documents=documents, metadatas=metas, embeddings=[[1.0, 0.0]] * len(ids))


@pytest.fixture(params=["qdrant", "pgvector"])
def counted(request, tmp_path, monkeypatch):
    """A filled collection and the list of rows each scroll returned."""
    if request.param == "qdrant":
        fake = request.getfixturevalue("fake_qdrant")
        _backend, col = _qdrant_collection(tmp_path)
        method, rows_of = "scroll_points", lambda result: result[0]
    else:
        fake = request.getfixturevalue("fake_pgvector")
        _backend, col = _pg_collection(tmp_path)
        method, rows_of = "scroll_rows", lambda result: result
    _fill(col)
    client = fake.instances[-1]
    original = getattr(client, method)
    reads: list = []

    def counting(*args, **kwargs):
        result = original(*args, **kwargs)
        reads.append(len(rows_of(result)))
        return result

    monkeypatch.setattr(client, method, counting)
    return col, reads


def test_logical_drawer_lookup_reads_only_its_chunks(counted):
    col, reads = counted
    record = _logical_chunk_group(col, "L")
    assert record["ids"] == ["L::0", "L::1"]
    assert reads == [2]

    reads.clear()
    records = _bulk_drawer_records(col, ["L", "M"])
    assert records["L"]["ids"] == ["L::0", "L::1"]
    assert records["M"]["ids"] == ["M::0"]
    assert reads == [0, 3]  # the direct id read, then the chunk groups


def test_bookkeeping_read_does_not_return_every_row(counted):
    col, reads = counted
    assert set(col.get(where=BOOKKEEPING_WHERE, include=["metadatas"]).ids) == {"reg", "sent"}
    assert reads == [2]


def test_every_or_read_path_is_narrowed(counted):
    col, reads = counted
    where = {"$or": [{"parent_drawer_id": "L"}, {"parent_entry_id": "M"}]}
    expected = {"L::0", "L::1", "M::0"}

    assert len(col.get_all_metadata(where=where)) == 3
    assert max(reads) == 3
    reads.clear()
    assert set(col.query(query_embeddings=[[1, 0]], n_results=9, where=where).ids[0]) == expected
    assert max(reads) == 3
    reads.clear()
    hits = col.lexical_search(query="needle", n_results=9, where=where).hits
    assert {hit.id for hit in hits} <= expected
    assert max(reads) == 3


def test_or_delete_removes_exactly_the_local_matches(counted):
    """A list-valued field contains "L" natively but does not equal it."""
    col, _reads = counted
    col.upsert(
        ids=["listed"],
        documents=["kept"],
        metadatas=[{"parent_drawer_id": ["L", "other"]}],
        embeddings=[[1.0, 0.0]],
    )
    before = set(col.get().ids)
    col.delete(where={"$or": [{"parent_drawer_id": "L"}, {"parent_entry_id": "L"}]})
    assert before - set(col.get().ids) == {"L::0", "L::1"}


@pytest.mark.parametrize("status", [400, 403])
def test_qdrant_refusing_the_narrowed_filter_falls_back_to_the_scan(
    tmp_path, request, monkeypatch, status
):
    """Strict mode rejects a filter on a field that has no payload index."""
    fake = request.getfixturevalue("fake_qdrant")
    _backend, col = _qdrant_collection(tmp_path)
    _fill(col)
    client = fake.instances[-1]
    original = client.scroll_points

    def strict(collection, *, qdrant_filter=None, **kwargs):
        if "parent_" in json.dumps(qdrant_filter or {}):
            raise qdrant._QdrantHTTPError(status, "Index required but not found")
        return original(collection, qdrant_filter=qdrant_filter, **kwargs)

    monkeypatch.setattr(client, "scroll_points", strict)
    assert _logical_chunk_group(col, "L")["ids"] == ["L::0", "L::1"]


def test_qdrant_server_error_on_the_narrowed_filter_is_not_hidden(tmp_path, request, monkeypatch):
    fake = request.getfixturevalue("fake_qdrant")
    _backend, col = _qdrant_collection(tmp_path)
    _fill(col)

    def broken(*_args, **_kwargs):
        raise qdrant._QdrantHTTPError(500, "boom")

    monkeypatch.setattr(fake.instances[-1], "scroll_points", broken)
    with pytest.raises(qdrant._QdrantHTTPError):
        col.get(where={"$or": [{"parent_drawer_id": "L"}, {"parent_entry_id": "L"}]})


def test_qdrant_or_filter_shape():
    q_filter = qdrant._qdrant_filter({"$or": [{"wing": "a"}, {"room": {"$in": ["r", "s"]}}]})
    assert q_filter == {
        "must": [
            {
                "should": [
                    {"must": [{"key": "metadata.wing", "match": {"value": "a"}}]},
                    {"must": [{"key": "metadata.room", "match": {"any": ["r", "s"]}}]},
                ]
            }
        ]
    }
    assert _fake_match_filter({"payload": {"metadata": {"room": "s"}}}, q_filter)
    assert not _fake_match_filter({"payload": {"metadata": {"room": "t"}}}, q_filter)
