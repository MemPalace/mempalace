"""Live-substrate conformance run for the pgvector backend (RFC 001).

Mirrors the fake-client arms of ``test_pgvector_backend.py`` against a real
PostgreSQL + pgvector server, plus live-only arms the in-memory fake cannot
exercise: the real ``<=>`` operator class, JSONB pushdown vs local-fallback
equivalence, multi-connection concurrent writers, and the advisory-lock
serialization of ``run_maintenance("reindex")``, and the lexical filter with the
case folding and trigram index of the server.

Gate: ``MEMPALACE_PGVECTOR_LIVE_DSN`` (a scratch database — every test creates
its own namespaced tables; never point this at a production palace).
"""

import json
import os
import random
import sys
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor

import pytest
from _backend_conformance import assert_partition_isolation
from _lexical_judge import expected_hits as _full_read

from mempalace.backends import (
    BackendError,
    BackendMismatchError,
    CollectionNotInitializedError,
    DimensionMismatchError,
    PalaceRef,
    pgvector as pgvector_module,
)
from mempalace.backends.pgvector import PgVectorBackend, _lexical_index_name, _token_pattern
from mempalace.lexical import tokenize

LIVE_DSN = os.environ.get("MEMPALACE_PGVECTOR_LIVE_DSN")

pytestmark = pytest.mark.skipif(
    not LIVE_DSN, reason="set MEMPALACE_PGVECTOR_LIVE_DSN (scratch DB) to run"
)


@pytest.fixture
def live(request, tmp_path):
    """Backend + collection on the live server, namespaced per test."""
    namespace = "conf_" + request.node.name.replace("[", "_").replace("]", "")[:40]
    backend = PgVectorBackend()
    created = []
    created_lock = threading.Lock()

    def make(path, name="drawers", create=True, ns=namespace, dsn=LIVE_DSN, backend_=None):
        b = backend_ or backend
        ref = PalaceRef(id=str(path), local_path=str(path), namespace=ns)
        col = b.get_collection(
            palace=ref, collection_name=name, create=create, options={"dsn": dsn, "namespace": ns}
        )
        # The concurrent tests call make() from worker threads; plain list
        # append is not guaranteed safe on every Python build.
        with created_lock:
            created.append(col)
        return col

    yield backend, make, namespace
    for col in created:
        try:
            col._client.drop_table(col._table)
        except Exception:
            pass
    backend.close()


def _seed(col):
    col.add(
        ids=["a", "b", "c"],
        documents=[
            "alpha backend note",
            "rareterm pgvector backend note",
            "frontend design note",
        ],
        metadatas=[
            {"wing": "project", "room": "backend", "rank": 1},
            {"wing": "project", "room": "backend", "rank": 3},
            {"wing": "project", "room": "frontend", "rank": 2},
        ],
        embeddings=[[1, 0], [0.9, 0.1], [0, 1]],
    )


def test_live_add_query_filters_lexical_and_marker(live, tmp_path):
    backend, make, _ns = live
    col = make(tmp_path)
    assert not os.path.isfile(tmp_path / "pgvector_backend.json")
    _seed(col)

    assert PgVectorBackend.detect(str(tmp_path))
    assert os.path.isfile(tmp_path / "pgvector_backend.json")
    assert col.count() == 3

    result = col.query(
        query_embeddings=[[1, 0]],
        n_results=3,
        where={"wing": "project"},
        include=["documents", "metadatas", "distances", "embeddings"],
    )
    # ORDER BY distance ASC is part of the query contract — assert the
    # exact ranking, not just membership.
    assert result.ids[0] == ["a", "b", "c"]
    assert result.embeddings[0][0] == pytest.approx([1.0, 0.0])

    hits = col.lexical_search(query="rareterm backend", n_results=2, where={"wing": "project"}).hits
    assert [hit.id for hit in hits] == ["b", "a"]


def test_live_requires_explicit_embeddings(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    with pytest.raises(ValueError, match="explicit embeddings"):
        col.add(ids=["a"], documents=["no vector"], metadatas=[{}])


def test_live_dimension_mismatch(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    with pytest.raises(DimensionMismatchError):
        col.upsert(ids=["b"], documents=["two"], metadatas=[{}], embeddings=[[1, 0, 0]])


def test_live_duplicate_ids_in_batch_rejected(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    with pytest.raises(ValueError, match="unique"):
        col.add(
            ids=["a", "a"], documents=["x", "y"], metadatas=[{}, {}], embeddings=[[1, 0], [0, 1]]
        )


def test_live_complex_filters_pushdown_vs_local_fallback(live, tmp_path):
    """$or / $contains route to local fallback, equality/$gte push down to
    JSONB SQL — on the live server both paths must agree with the fake."""
    _backend, make, _ns = live
    col = make(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["alpha", "beta", "gamma"],
        metadatas=[
            {"wing": "x", "rank": 1, "tags": "core,vector"},
            {"wing": "y", "rank": 3, "tags": "sqlite,exact"},
            {"wing": "z", "rank": 2, "tags": "old"},
        ],
        embeddings=[[1, 0], [0.9, 0.1], [0, 1]],
    )

    or_hits = col.get(where={"$or": [{"wing": "x"}, {"wing": "z"}]})
    assert set(or_hits.ids) == {"a", "c"}

    contains = col.get(where={"tags": {"$contains": "sqlite"}})
    assert contains.ids == ["b"]

    ranked = col.query(query_embeddings=[[1, 0]], n_results=3, where={"rank": {"$gte": 2}})
    assert ranked.ids[0] == ["b", "c"]

    eq_pushdown = col.get(where={"wing": "y"})
    assert eq_pushdown.ids == ["b"]


def test_live_marker_rejects_target_change(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])

    backend2 = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    try:
        with pytest.raises(BackendMismatchError):
            backend2.get_collection(
                palace=palace,
                collection_name="drawers",
                create=True,
                options={"dsn": "postgresql://other-host:5432/other"},
            )
    finally:
        backend2.close()


def test_live_marker_backend_mismatch(live, tmp_path):
    from mempalace.palace import resolve_backend_name

    _backend, make, _ns = live
    col = make(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])

    assert resolve_backend_name(str(tmp_path)) == "pgvector"
    with pytest.raises(BackendMismatchError):
        resolve_backend_name(str(tmp_path), explicit="qdrant")


def test_live_rejects_pure_remote_palace(live):
    backend = PgVectorBackend()
    palace = PalaceRef(id="tenant-remote", local_path=None, namespace="tenant-remote")
    try:
        with pytest.raises(BackendError, match="local palace path"):
            backend.get_collection(
                palace=palace, collection_name="drawers", create=True, options={"dsn": LIVE_DSN}
            )
    finally:
        backend.close()


def test_live_missing_table_after_marker_is_not_initialized(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    col._client.drop_table(col._table)

    assert col.health().ok is False
    with pytest.raises(CollectionNotInitializedError):
        col.count()


def test_live_cross_palace_isolation_conformance(live, tmp_path):
    backend, make, _ns = live
    cols = [make(tmp_path / label) for label in ("alpha", "beta")]
    assert cols[0]._table != cols[1]._table
    assert_partition_isolation(backend, cols[0], cols[1], embedding=[1.0, 0.0])


def test_live_cross_namespace_isolation_conformance(live, tmp_path):
    """The cschnatz arm: same DSN, two namespaces, no leakage either way."""
    assert "supports_namespace_isolation" in PgVectorBackend.capabilities
    backend, make, ns = live
    col_a = make(tmp_path / "tenant-a", ns=f"{ns}_a")
    col_b = make(tmp_path / "tenant-b", ns=f"{ns}_b")
    assert col_a._table != col_b._table
    assert_partition_isolation(backend, col_a, col_b, embedding=[1.0, 0.0])


def test_live_cosine_operator_ranking_ground_truth(live, tmp_path):
    """The real ``<=>`` operator class must rank by cosine distance exactly
    as the fake's local math claims (our #1679 Q2-adjacent point: distance
    semantics should be a contract fact; here we verify the live operator)."""
    _backend, make, _ns = live
    col = make(tmp_path)
    col.add(
        ids=["same", "close", "orthogonal", "opposite"],
        documents=["d1", "d2", "d3", "d4"],
        metadatas=[{}, {}, {}, {}],
        embeddings=[[1, 0], [0.9, 0.1], [0, 1], [-1, 0]],
    )
    result = col.query(query_embeddings=[[1, 0]], n_results=4, include=["distances"])
    assert result.ids[0] == ["same", "close", "orthogonal", "opposite"]
    distances = result.distances[0]
    assert distances[0] == pytest.approx(0.0, abs=1e-6)
    assert distances[2] == pytest.approx(1.0, abs=1e-6)
    assert distances[3] == pytest.approx(2.0, abs=1e-6)


def test_live_concurrent_writers_distinct_connections(live, tmp_path):
    """8 backends (8 connections) upserting distinct rows into the same
    table concurrently — the multi-daemon-writer shape from production."""
    _backend, make, ns = live
    seed_col = make(tmp_path)
    seed_col.upsert(ids=["seed"], documents=["seed"], metadatas=[{}], embeddings=[[1, 0]])

    errors = []

    def writer(worker):
        backend = PgVectorBackend()
        # The marker file is already written by the seed step. upsert()
        # rewrites it on every call with a plain open("w"), so 8 backends
        # sharing one local_path would race on the same file — a test-design
        # artifact (and a known sharing-violation hazard on Windows), not
        # the contract under test here. Stub it for the concurrent phase.
        backend._write_marker = lambda *args, **kwargs: None
        try:
            col = make(tmp_path, backend_=backend)
            for i in range(25):
                col.upsert(
                    ids=[f"w{worker}-r{i}"],
                    documents=[f"row {i} from worker {worker}"],
                    metadatas=[{"worker": worker}],
                    embeddings=[[1.0, float(i) / 100]],
                )
        except Exception as exc:  # noqa: BLE001 - collected for the report
            errors.append(repr(exc))
        finally:
            backend.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(writer, range(8)))

    assert errors == [], f"concurrent writers raised: {errors[:3]}"
    assert seed_col.count() == 1 + 8 * 25


def test_live_reindex_advisory_lock_race(live, tmp_path):
    """Two connections racing run_maintenance('reindex') — the #1732
    advisory-lock behavior: exactly one 'ran', the loser learns
    'already_running' (or 'noop' after the winner finishes), nobody stacks
    a second ACCESS EXCLUSIVE build and nobody raises."""
    _backend, make, ns = live
    col = make(tmp_path)
    col.add(
        ids=[f"r{i}" for i in range(50)],
        documents=[f"doc {i}" for i in range(50)],
        metadatas=[{} for _ in range(50)],
        embeddings=[[1.0, float(i)] for i in range(50)],
    )
    assert col.maintenance_state()["vector_index"] is None

    barrier = threading.Barrier(2)
    statuses, errors = [], []

    def race():
        backend = PgVectorBackend()
        try:
            racer = make(tmp_path, backend_=backend)
            barrier.wait(timeout=10)
            result = racer.run_maintenance("reindex")
            statuses.append(result.status)
        except Exception as exc:  # noqa: BLE001 - collected for the report
            errors.append(repr(exc))
        finally:
            backend.close()

    threads = [threading.Thread(target=race) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == [], f"reindex race raised: {errors}"
    # The index does not exist beforehand, so exactly one racer must win
    # the advisory lock and build it.
    assert statuses.count("ran") == 1
    assert all(s in {"ran", "already_running", "noop"} for s in statuses), statuses
    state = col.maintenance_state()
    assert state["vector_index"] == "hnsw"
    assert state["index_build_complete"] is True


def test_live_analyze_maintenance(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    result = col.run_maintenance("analyze")
    assert result.status == "ran"


# ---------------------------------------------------------------------------
# Lexical filter pushdown
#
# Run this module on a database with a UTF-8 locale and on one with the C
# locale: they fold case differently, and the filter must not care.
# ---------------------------------------------------------------------------

_DOCUMENTS = {
    "sigma": "\u039f\u0394\u039f\u03a3 \u0391\u0398\u0397\u039d\u0391",
    "sigma_low": "\u03bf\u03b4\u03bf\u03c2 \u03ba\u03b1\u03b9 \u03bf\u03b4\u03bf\u03c3",
    "sigma_dot": "\u039f\u0394\u039f\u03a3.x",
    "french": "\u00c9COLE et caf\u00e9",
    "french_low": "une \u00e9cole",
    "dotted_i": "SK\u0130 resort \u0130stanbul",
    "capital_i": "INDEX file SKI",
    "kelvin": "300 \u212aelvin and \u212aILO",
    "russian": "\u0421\u0415\u0420\u0412\u0415\u0420 down",
    "chinese": "\u8bb0\u5fc6\u5bab\u6bbf\u7b14\u8bb0 alpha",
    "japanese": "\u6771\u4eac\u3067\u4f1a\u8b70\u304c\u3042\u308a\u307e\u3057\u305f \u4f1a\u8b70",
    "arabic": "\u0642\u0635\u0631 \u0627\u0644\u0630\u0627\u0643\u0631\u0629",
    "nul": "ab\x00cd \udc80 efgh",
    "escaped_look": "\x01mpesc:ab\\0cd",
    "under": "def foo_bar(): pass",
    "not_under": "def fooxbar(): pass",
    "developer": "ping user@example.com see /etc/nginx/nginx.conf npm.install 3.14",
    "hostile": "50% a\\b 'quoted' [x] (y) a|b ^ $ .* alpha",
    "empty": "",
    "marks": "! ? .",
}


def _filtered(col, query, n_results, where=None, use_index=None):
    """Ids and scores of ``lexical_search``, which must not read every row.

    ``use_index`` makes the server use the trigram index wherever it can, or
    never. ``None`` leaves the choice to the planner.
    """

    def no_full_read(*args, **kwargs):
        raise AssertionError("lexical_search fell back to a full read")

    client = col._client
    if use_index is not None:
        client._execute(f"SET enable_seqscan = {'off' if use_index else 'on'}")
        client._execute(f"SET enable_bitmapscan = {'on' if use_index else 'off'}")
    client.scroll_rows = no_full_read
    try:
        hits = col.lexical_search(query=query, n_results=n_results, where=where).hits
    finally:
        del client.scroll_rows
        client._execute("RESET enable_seqscan")
        client._execute("RESET enable_bitmapscan")
    return [(hit.id, hit.score) for hit in hits]


def _add_documents(col, documents):
    ids = list(documents)
    col.upsert(
        ids=ids,
        documents=[documents[doc_id] for doc_id in ids],
        metadatas=[{"wing": f"w{i % 3}", "tags": ["w1", "x"]} for i in range(len(ids))],
        embeddings=[[1, 0] for _ in ids],
    )


def _vacuum(col):
    connection = col._client._connect()
    connection.autocommit = True
    connection.execute(f'VACUUM ANALYZE "{col._table}"')
    connection.autocommit = False


def _older_client_upsert(col, doc_id, document):
    """The write of a release that does not know the token count columns."""
    col._client._execute(
        f'INSERT INTO "{col._table}" (id, document, metadata, embedding, updated_at) '
        "VALUES (%s, %s, '{}'::jsonb, '[1,0]'::vector, clock_timestamp()) "
        "ON CONFLICT (id) DO UPDATE SET document = EXCLUDED.document, "
        "metadata = EXCLUDED.metadata, embedding = EXCLUDED.embedding, "
        "updated_at = EXCLUDED.updated_at",
        [doc_id, document],
    )


def _older_table(col, documents):
    """Turn the collection's table into one that a release without counts made."""
    table = col._table
    col._client._execute(
        f"CREATE TABLE \"{table}\" (id text PRIMARY KEY, document text NOT NULL DEFAULT '', "
        "metadata jsonb NOT NULL DEFAULT '{}'::jsonb, embedding vector(2), updated_at timestamptz)"
    )
    for doc_id, document in documents.items():
        _older_client_upsert(col, doc_id, document)


@pytest.mark.parametrize("use_index", [True, False])
def test_live_lexical_filter_equals_a_full_read(live, tmp_path, use_index):
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, _DOCUMENTS)
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    queries = [*_DOCUMENTS.values(), *(text.lower() for text in _DOCUMENTS.values())]
    queries += [
        "\u03bf\u03b4\u03bf\u03c2",
        "\u00e9cole",
        "ski",
        "index",
        "kelvin",
        "kilo",
        "\u4f1a\u8b70",
        "\u8bb0",
    ]
    queries += ["foo_bar", "a_c", "%", "\\", "[x]", "alpha | beta", "cd", "absent"]
    compared = 0
    for query in queries:
        if not tokenize(query):
            assert col.lexical_search(query=query).hits == []
            continue
        for where in (None, {"wing": "w1"}, {"wing": {"$ne": "w1"}}, {"wing": {"$nin": ["w1"]}}):
            for n_results in (1, 5, 100):
                expected = _full_read(col, query, n_results, where)
                hits = _filtered(col, query, n_results, where, use_index)
                assert hits == expected, (query, where)
                compared += 1
    assert compared > 400

    for query, doc_id in [
        ("\u03bf\u03b4\u03bf\u03c2", "sigma"),
        ("\u00e9cole", "french"),
        ("ski", "dotted_i"),
        ("kelvin", "kelvin"),
        ("cd", "nul"),
    ]:
        assert doc_id in [hit for hit, _ in _filtered(col, query, 100)], query


def test_live_lexical_filter_finds_every_cased_character(live, tmp_path):
    """Through the index, whose own lowercasing follows the database locale."""
    _backend, make, _ns = live
    col = make(tmp_path)
    documents = {}
    for code in range(sys.maxunicode + 1):
        char = chr(code)
        if char.lower() != char:
            documents[f"{code:x}-in"] = f"qq{char}qq"
            documents[f"{code:x}-end"] = f"qqq{char}"
    _add_documents(col, documents)
    col._client._execute("SET enable_seqscan = off")
    # One statement for all tokens: a pattern per row, taken from a list.
    ids, patterns = [], []
    for doc_id, document in documents.items():
        for token in tokenize(document):
            ids.append(doc_id)
            patterns.append(_token_pattern([token], col._client.case_forms()))
    missed = []
    for start in range(0, len(ids), 500):
        missed += col._client._execute(
            "SELECT want.id FROM unnest(%s::text[], %s::text[]) AS want(id, pattern) "
            f'WHERE NOT EXISTS (SELECT 1 FROM (SELECT id FROM "{col._table}" '
            'WHERE document COLLATE "C" ~ want.pattern OFFSET 0) AS found '
            "WHERE found.id = want.id)",
            [ids[start : start + 500], patterns[start : start + 500]],
            fetch=True,
        )
    assert len(ids) > 2000 and missed == []


def test_live_search_uses_the_index_and_fetches_only_the_matches(live, tmp_path):
    """The planner decides by itself, and the server tells what it did."""
    _backend, make, _ns = live
    col = make(tmp_path)
    filler = " ".join(f"filler{i}" for i in range(60))
    documents = {f"d{i:04d}": f"{filler} number {i}" for i in range(3000)}
    for i in range(0, 3000, 600):
        documents[f"d{i:04d}"] += " \u039f\u0394\u039f\u03a3 needle"
    _add_documents(col, documents)
    # As autovacuum does: rows that wait in the index's pending list make it look dear.
    _vacuum(col)
    client = col._client
    client.case_forms()
    execute, row, statements, fetched = client._execute, client._row, [], []

    def recording_execute(sql, params=None, **kwargs):
        statements.append((sql, params))
        return execute(sql, params, **kwargs)

    def recording_row(record, **kwargs):
        fetched.append(record[0])
        return row(record, **kwargs)

    client._execute, client._row = recording_execute, recording_row
    try:
        for query in ("needle", "\u03bf\u03b4\u03bf\u03c2"):
            statements.clear()
            fetched.clear()
            hits = _filtered(col, query, 10)
            assert len(hits) == 5
            assert sorted(fetched) == sorted(doc_id for doc_id, _ in hits)
            [(sql, params)] = [entry for entry in statements if "UNION ALL" in entry[0]]
            [(plan,)] = execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params, fetch=True)
            plan = plan if isinstance(plan, list) else json.loads(plan)
            nodes, scans = [plan[0]["Plan"]], []
            while nodes:
                node = nodes.pop()
                nodes.extend(node.get("Plans", []))
                if node.get("Index Name") == _lexical_index_name(col._table):
                    scans.append(node["Actual Rows"])
            # With the C locale the index holds no letter outside ASCII.
            assert scans == [5] or not query.isascii(), plan
    finally:
        del client._execute, client._row
    assert _filtered(col, "needle", 10) == _full_read(col, "needle", 10)


def test_live_equal_scores_come_in_the_order_of_their_ids(live, tmp_path):
    """Wherever the rows lie in the table, and with a full read too."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"z": "alpha beta", "a": "alpha beta"})
    assert [doc_id for doc_id, _ in _filtered(col, "alpha", 1)] == ["a"]
    ids = [f"m{i * 37 % 300:03d}" for i in range(300)]
    for start in range(0, 300, 50):
        _add_documents(col, {doc_id: "alpha beta" for doc_id in ids[start : start + 50]})
    _add_documents(col, {f"n{i}": "gamma" for i in range(20)})
    for doc_id in ids[::11]:
        _older_client_upsert(col, doc_id, "alpha beta")
    col.delete(ids=["z", *ids[::5]])
    _vacuum(col)
    _add_documents(col, {f"b{i}": "alpha beta" for i in range(30)})
    for use_index in (True, False):
        for where in (None, {"wing": "w1"}, {"$or": [{"wing": "w1"}, {"wing": "w2"}]}):
            for n_results in (1, 2, 50, 100, 270, 271, 500):
                expected = _full_read(col, "alpha", n_results, where)
                if where and "$or" in where:
                    hits = col.lexical_search(query="alpha", n_results=n_results, where=where).hits
                    hits = [(hit.id, hit.score) for hit in hits]
                else:
                    hits = _filtered(col, "alpha", n_results, where, use_index)
                assert hits == expected, (use_index, where, n_results)


def test_live_metadata_lists_do_not_match_a_part_of_themselves(live, tmp_path):
    """JSONB containment finds ["x"] in ["x", "y"], equality does not."""
    _backend, make, _ns = live
    col = make(tmp_path)
    values = {
        "a": ["x", "y"],
        "z": ["x"],
        "s": "x",
        "o": {"k": "x", "l": "y"},
        "p": {"k": "x"},
        "n": None,
        "t": True,
        "i": 1,
        "f": 1.5,
        "xy": "xy",
    }
    col.upsert(
        ids=[*values, "missing"],
        documents=[f"alpha {'beta ' * i}" for i in range(len(values) + 1)],
        metadatas=[*({"wing": value} for value in values.values()), {}],
        embeddings=[[1, 0]] * (len(values) + 1),
    )
    operands = ["x", "xy", ["x"], ["x", "y"], [], {"k": "x"}, None, True, False, 0, 1, 1.0, 1.5]
    wheres = [{"wing": value} for value in operands if not isinstance(value, dict)]
    wheres += [{"wing": {op: value}} for op in ("$eq", "$ne") for value in operands]
    wheres += [
        {"wing": {op: value}}
        for op in ("$in", "$nin")
        for value in ([], *([x] for x in operands), ["x", ["x"]], ["x", None], ["x", "xy"])
    ]
    wheres += [{"$and": [where, {"wing": {"$ne": "nothing"}}]} for where in list(wheres)]
    for where in wheres:
        hits = col.lexical_search(query="alpha", n_results=20, where=where).hits
        expected = _full_read(col, "alpha", 20, where)
        assert [(hit.id, hit.score) for hit in hits] == expected, where


def test_live_window_smaller_than_the_matches(live, tmp_path):
    """50 of 60 drawers match and 9 are asked for: the best 9 must come back."""
    _backend, make, _ns = live
    col = make(tmp_path)
    rng = random.Random(5)
    documents = {"short00": "we shipped the alpha and beta change today"}
    for i in range(49):
        words = [
            rng.choice(["alpha", "beta", "note", "release"]) for _ in range(rng.randint(3, 70))
        ]
        documents[f"match{i:02d}"] = "alpha " + " ".join(words)
    for i in range(10):
        documents[f"noise{i:02d}"] = f"unrelated gamma delta text {i}"
    _add_documents(col, documents)
    assert len(_full_read(col, "alpha beta", 100)) == 50
    for n_results in (1, 9, 30, 100):
        assert _filtered(col, "alpha beta", n_results) == _full_read(col, "alpha beta", n_results)


def test_live_older_client_updates_a_counted_row(live, tmp_path):
    """The count of the text before the update must not be used."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"a": "alpha beta", "b": "alpha", "c": "gamma"})
    _older_client_upsert(col, "a", "alpha " + "long text " * 50)
    _older_client_upsert(col, "d", "alpha new row")
    assert col.maintenance_state()["lexical_uncounted_rows"] == 2
    assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)

    result = col.run_maintenance("lexical")
    assert result.status == "ran" and result.stats["rows_counted"] == 2
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)


def test_live_rewrite_with_the_same_time_and_length_retires_the_count(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"a": "alpha beta gamma", "b": "alpha", "c": "gamma alpha"})
    for document in ("alpha beta_gamma", "alpha_beta alpha", "alpha beta gamma"):
        col._client._execute(
            f"UPDATE \"{col._table}\" SET document = %s WHERE id = 'a'", [document]
        )
        assert col.maintenance_state()["lexical_uncounted_rows"] == 1
        assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)
        assert col.run_maintenance("lexical").stats["rows_counted"] == 1
        assert col.maintenance_state()["lexical_uncounted_rows"] == 0
        assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)


def test_live_rewrite_in_the_transaction_that_wrote_the_count(live, tmp_path):
    """Same transaction, time and length, but six tokens where there was one."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"old": "bb_bb_bb_bb_bb_bb", "l": "aa aa " + "x1 " * 9, "s": "aa"})
    connection = col._client._connect()
    connection.execute(
        f'INSERT INTO "{col._table}" (id, document, metadata, updated_at, token_count_v1, '
        "token_count_v1_for) SELECT 'new', document, metadata, updated_at, token_count_v1, "
        f"token_count_v1_for FROM \"{col._table}\" WHERE id = 'old'"
    )
    connection.execute(
        f"UPDATE \"{col._table}\" SET document = 'bb bb bb bb bb bb' WHERE id = 'new'"
    )
    connection.commit()
    assert col.maintenance_state()["lexical_uncounted_rows"] == 1
    for query in ("aa", "bb"):
        assert _filtered(col, query, 10) == _full_read(col, query, 10)


def test_live_row_without_a_count_is_counted_by_the_search(live, tmp_path):
    """The checksum still fits, but the count itself is gone."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"l": "aa aa xx", "s": "aa", "b": "bb bb bb bb bb bb"})
    col._client._execute(f"UPDATE \"{col._table}\" SET token_count_v1 = NULL WHERE id = 'b'")
    assert col.maintenance_state()["lexical_uncounted_rows"] == 1
    hits = _filtered(col, "aa", 10)
    assert hits == _full_read(col, "aa", 10) and hits[0][0] == "l"
    assert col.run_maintenance("lexical").stats["rows_counted"] == 1
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0


def test_live_count_follows_the_flag_that_decides_the_text(live, tmp_path):
    """Without its flag, the stored form of a text with a NUL is the text."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"nul": "alpha\x00cd \udc80 efgh", "b": "alpha beta"})
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    for metadata in ("{}", '{"_mempalace_escaped": 0}', '{"_mempalace_escaped": "0"}'):
        col._client._execute(
            f"UPDATE \"{col._table}\" SET metadata = %s::jsonb WHERE id = 'nul'", [metadata]
        )
        assert col.maintenance_state()["lexical_uncounted_rows"] == 1, metadata
        assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)
        assert col.run_maintenance("lexical").stats["rows_counted"] == 1
        assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)


def test_live_copied_table_without_a_generated_checksum(live, tmp_path):
    """``CREATE TABLE AS`` copies the checksum as plain text, which can go stale."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"a": "alpha_beta", "b": "alpha"})
    execute, original = col._client._execute, f"old_{col._table[-12:]}"
    execute(f'ALTER TABLE "{col._table}" RENAME TO "{original}"')
    try:
        execute(f'CREATE TABLE "{col._table}" AS TABLE "{original}"')
        execute(f'ALTER TABLE "{col._table}" ADD PRIMARY KEY (id)')
        execute(f"UPDATE \"{col._table}\" SET document = 'alpha beta' WHERE id = 'a'")
        assert col.maintenance_state()["lexical_pushdown"] is False
        hits = [(hit.id, hit.score) for hit in col.lexical_search(query="alpha").hits]
        assert hits == _full_read(col, "alpha")
        assert col.run_maintenance("lexical").stats["columns_added"] is True
        assert col.maintenance_state()["lexical_uncounted_rows"] == 0
        assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)
    finally:
        execute(f'DROP TABLE "{original}"')


def test_live_role_with_rights_on_the_older_columns_only(live, tmp_path):
    """It writes and searches as before; its rows have no count."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"a": "alpha beta", "b": "alpha"})
    execute, role = col._client._execute, f"role_{col._table[-12:]}"
    older = "id, document, metadata, embedding, updated_at"
    execute(f'CREATE ROLE "{role}"')
    try:
        execute(
            f"GRANT SELECT ({older}), INSERT ({older}), UPDATE ({older}) "
            f'ON "{col._table}" TO "{role}"'
        )
        execute(f'SET ROLE "{role}"')
        _add_documents(col, {"a": "alpha gamma delta", "c": "alpha new"})
        hits = [(hit.id, hit.score) for hit in col.lexical_search(query="alpha").hits]
        assert len(hits) == 3 and hits == _full_read(col, "alpha")
        execute("RESET ROLE")
        assert col.maintenance_state()["lexical_uncounted_rows"] == 2
        assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)
    finally:
        execute("RESET ROLE")
        execute(f'DROP OWNED BY "{role}"')
        execute(f'DROP ROLE "{role}"')


def test_live_text_too_large_for_the_index(live, tmp_path, monkeypatch):
    """The index leaves the row out, and every search fetches it."""
    _backend, make, _ns = live
    monkeypatch.setattr(pgvector_module, "_IS_INDEXED", "octet_length(document) < 100")
    col = make(tmp_path)
    _add_documents(col, {"big": "needle " + "text " * 40, "a": "needle", "b": "other"})
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    for use_index in (True, False):
        for query in ("needle", "text", "other"):
            assert _filtered(col, query, 10, None, use_index) == _full_read(col, query, 10)
    rows, size, total = col._client.lexical_candidates(col._table, tokens=["other"], where=None)
    assert (sorted(row["id"] for row in rows), size, total) == (["b", "big"], 3, 43)


def test_live_count_of_other_unicode_tables_is_not_used(live, tmp_path, monkeypatch):
    """A client on another Python counts again, and so does its maintenance."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"a": "alpha \U00011f04\U00011f04", "b": "alpha", "c": "gamma"})
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    for name in ("_IS_COUNTED", "_COUNTED_FOR"):
        changed = getattr(pgvector_module, name).replace(unicodedata.unidata_version, "0.0.0")
        monkeypatch.setattr(pgvector_module, name, changed)
    # This client counts double, so a stored count that it trusted would show.
    monkeypatch.setattr(pgvector_module, "tokenize", lambda text: tokenize(text) * 2)
    _rows, size, total = col._client.lexical_candidates(col._table, tokens=["alpha"], where=None)
    assert (size, total) == (3, 2 * sum(len(tokenize(row["document"])) for row in col._rows()))
    assert col.run_maintenance("lexical").stats["rows_counted"] == 3
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0


def test_live_older_table_is_prepared_by_maintenance_only(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    _older_table(col, {"a": "alpha beta", "b": "\u039f\u0394\u039f\u03a3", "c": "gamma"})
    state = col.maintenance_state()
    assert state["row_count"] == 3
    assert state["lexical_pushdown"] is False and state["lexical_uncounted_rows"] is None

    # A server process: it searches first, then writes. Neither changes the table.
    assert col.query(query_embeddings=[[1, 0]], n_results=1).ids[0]
    expected = _full_read(col, "alpha", 10)
    assert [(hit.id, hit.score) for hit in col.lexical_search(query="alpha").hits] == expected
    _add_documents(col, {"d": "alpha delta"})
    assert col.maintenance_state()["lexical_pushdown"] is False

    # Another process prepares the table; the first one notices at once.
    other_backend = PgVectorBackend()
    try:
        other = make(tmp_path, backend_=other_backend)
        assert other.run_maintenance("lexical").stats == {
            "columns_added": True,
            "rows_counted": 4,
            "index_created": True,
        }
        assert other.run_maintenance("lexical").status == "noop"
    finally:
        other_backend.close()
    _add_documents(col, {"e": "alpha epsilon"})
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    for query in ("alpha", "\u03bf\u03b4\u03bf\u03c2"):
        assert _filtered(col, query, 10) == _full_read(col, query, 10)


@pytest.mark.parametrize("older_client", [True, False])
def test_live_writer_replaces_a_row_while_it_is_counted(live, tmp_path, monkeypatch, older_client):
    """The row changes after the count was made and before it is stored."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _older_table(col, {f"d{i}": f"alpha text {i}" for i in range(5)})
    writer_backend = PgVectorBackend()
    writer = make(tmp_path, backend_=writer_backend)
    monkeypatch.setattr(pgvector_module, "_COUNT_BATCH", 2)
    execute = col._client._execute
    replaced = []

    def execute_with_a_second_writer(sql, params=None, **kwargs):
        if "UPDATE" in sql and not replaced:
            doc_id = params[0][0]
            replaced.append(doc_id)
            document = "alpha " + "much longer text " * 20
            if older_client:
                _older_client_upsert(writer, doc_id, document)
            else:
                _add_documents(writer, {doc_id: document})
        return execute(sql, params, **kwargs)

    monkeypatch.setattr(col._client, "_execute", execute_with_a_second_writer)
    try:
        assert col.run_maintenance("lexical").status == "ran"
    finally:
        writer_backend.close()
    assert replaced == ["d0"]
    # The new client's own count stays; the older client's row is still uncounted.
    assert col.maintenance_state()["lexical_uncounted_rows"] == (1 if older_client else 0)
    assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)
    col.run_maintenance("lexical")
    assert col.maintenance_state()["lexical_uncounted_rows"] == 0
    assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)


def test_live_maintenance_does_not_wait_for_a_row_that_a_writer_holds(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    _older_table(col, {"a": "alpha", "b": "alpha beta"})
    col.run_maintenance("lexical")
    _older_client_upsert(col, "a", "alpha gamma")
    _older_client_upsert(col, "b", "alpha delta epsilon")
    writer_backend = PgVectorBackend()
    try:
        writer = make(tmp_path, backend_=writer_backend)._client._connect()
        writer.execute(f"UPDATE \"{col._table}\" SET updated_at = now() WHERE id = 'a'")
        col._client._execute("SET lock_timeout = '300ms'")
        assert col.run_maintenance("lexical").stats["rows_counted"] == 1
        writer.commit()
    finally:
        writer_backend.close()
    assert col.run_maintenance("lexical").stats["rows_counted"] == 1
    assert _filtered(col, "alpha", 10) == _full_read(col, "alpha", 10)


def test_live_prepared_table_needs_no_table_lock(live, tmp_path):
    """A reader in an open transaction delays neither maintenance nor a write."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"a": "alpha"})
    reader_backend = PgVectorBackend()
    try:
        reader = make(tmp_path, backend_=reader_backend)._client._connect()
        reader.execute(f'SELECT count(*) FROM "{col._table}"')  # transaction stays open
        fresh_backend = PgVectorBackend()
        try:
            fresh = make(tmp_path, backend_=fresh_backend)
            fresh._client._execute("SET lock_timeout = '300ms'")
            assert fresh.run_maintenance("lexical").status == "noop"
            _add_documents(fresh, {"b": "alpha beta"})
            assert fresh.count() == 2
        finally:
            fresh_backend.close()
        reader.rollback()
    finally:
        reader_backend.close()


def test_live_lexical_maintenance_runs_in_one_session_at_a_time(live, tmp_path):
    _backend, make, _ns = live
    col = make(tmp_path)
    _older_table(col, {"a": "alpha"})
    other_backend = PgVectorBackend()
    try:
        other = make(tmp_path, backend_=other_backend)
        answers = []
        execute = col._client._execute

        def ask_the_other(sql, params=None, **kwargs):
            if sql.startswith("ALTER TABLE"):
                answers.append(other.run_maintenance("lexical").status)
            return execute(sql, params, **kwargs)

        col._client._execute = ask_the_other
        assert col.run_maintenance("lexical").status == "ran"
        assert answers == ["already_running"]
        assert other.run_maintenance("lexical").status == "noop"
    finally:
        other_backend.close()


def test_live_large_document_is_stored_and_found(live, tmp_path):
    """Over the 1 MB limit of a tsvector, which is why the index is not one."""
    _backend, make, _ns = live
    col = make(tmp_path)
    _add_documents(col, {"big": " ".join(f"w{i}" for i in range(300_000)), "small": "w1"})
    assert [doc_id for doc_id, _ in _filtered(col, "w299999", 5)] == ["big"]
