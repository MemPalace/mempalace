import json
import os
import re
import sys
import threading
import types
import unicodedata
from hashlib import md5, sha256

import pytest
from _backend_conformance import (
    assert_partition_isolation,
    assert_update_skips_missing_ids,
    assert_where_filters_conform,
    assert_write_batch_validated,
)
from _lexical_judge import expected_hits as _full_read

from mempalace.backends import (
    BackendError,
    BackendMismatchError,
    CollectionNotInitializedError,
    DimensionMismatchError,
    PalaceRef,
    available_backends,
    pgvector as pgvector_module,
)
from mempalace.backends._filters import matches_where
from mempalace.backends._remote_common import as_vector_array
from mempalace.backends.base import UnsupportedCapabilityError, UnsupportedFilterError
from mempalace.backends.pgvector import (
    PgVectorBackend,
    _case_forms,
    _PgVectorClient,
    _PgVectorConfig,
    _shared_namespace_key,
    _shared_namespace_slug,
    _token_pattern,
    _vector_distance,
)
from mempalace.lexical import tokenize


def _utc_form(value) -> bool:
    """The real backend's UTC-suffix predicate on ``metadata->>field``."""
    return isinstance(value, str) and (value.endswith("+00:00") or value[-1:] in ("Z", "z"))


def _sql_text_key(value) -> tuple:
    """``metadata->>field DESC NULLS LAST`` emulated: text order, missing last."""
    if not isinstance(value, str) or not value:
        return (0, "")
    return (1, value)


# A server that lowercases nothing itself, as the C locale does outside ASCII.
_PYTHON_FORMS = _case_forms({})


class _FakePgVectorClient:
    """In-memory stand-in for the psycopg-backed client.

    Stores rows per table so the same-instance/different-table isolation the
    real backend gets from Postgres is exercised deterministically in CI. The
    real client pushes filters/ranking to SQL; this fake applies the same
    Python filter + cosine ranking the local-fallback path uses.
    """

    instances: list = []

    def __init__(self, _config):
        self.tables: dict = {}
        self.query_calls: list = []
        self.scroll_calls: list = []
        self.id_lookups: list = []
        self.facet_calls: list = []
        self.lexical_calls: list = []
        self.lexical_fetched: list = []
        # False stands for a table made before the token count columns.
        self.token_counts = True
        _FakePgVectorClient.instances.append(self)

    def ping(self):
        return None

    def ensure_extension(self):
        return None

    def table_exists(self, table):
        return table in self.tables

    def table_dimension(self, table):
        return self.tables.get(table, {}).get("dimension")

    def create_table(self, table, dimension):
        self.tables.setdefault(table, {"dimension": dimension, "rows": {}})

    def upsert_rows(self, table, rows):
        store = self.tables.setdefault(
            table,
            {"dimension": len(rows[0]["embedding"]) if rows else 0, "rows": {}},
        )
        for row in rows:
            store["rows"][row["id"]] = dict(row)

    def _filtered(self, table, where):
        rows = list(self.tables.get(table, {"rows": {}})["rows"].values())
        return [row for row in rows if matches_where(row.get("metadata") or {}, where)]

    def has_token_counts(self, table):
        return self.token_counts and table in self.tables

    def lexical_candidates(self, table, *, tokens, where):
        self.lexical_calls.append((tokens, where))
        rows = self._filtered(table, where)
        # Python's ``re`` reads the pattern as Postgres does. What the server
        # really matches is covered by test_live_pgvector_conformance.py.
        matching = [
            row for row in rows if re.search(_token_pattern(tokens, _PYTHON_FORMS), row["document"])
        ]
        self.lexical_fetched.append([row["id"] for row in matching])
        return matching, len(rows), sum(len(tokenize(row["document"])) for row in rows)

    def query_rows(self, table, *, vector, limit, where, with_embedding):
        self.query_calls.append(where)
        q = as_vector_array(vector)
        scored = []
        for row in self._filtered(table, where):
            distance = _vector_distance(q, row.get("embedding"))
            if distance is not None:
                scored.append((distance, row))
        scored.sort(key=lambda item: item[0])
        out = []
        for distance, row in scored[:limit]:
            item = {
                "id": row["id"],
                "document": row["document"],
                "metadata": row.get("metadata") or {},
                "embedding": row.get("embedding") if with_embedding else None,
                "distance": distance,
            }
            out.append(item)
        return out

    def scroll_rows(
        self,
        table,
        *,
        where=None,
        ids=None,
        with_embedding=False,
        with_document=True,
        limit=None,
        offset=None,
        order_field=None,
        order_form=None,
    ):
        self.scroll_calls.append(
            {
                "where": where,
                "limit": limit,
                "offset": offset,
                "with_document": with_document,
                "order_field": order_field,
                **({"order_form": order_form} if order_form is not None else {}),
            }
        )
        if ids is not None:
            self.id_lookups.append(list(ids))
            store = self.tables.get(table, {"rows": {}})["rows"]
            rows = [store[item] for item in ids if item in store]
            rows = [row for row in rows if matches_where(row.get("metadata") or {}, where)]
        else:
            rows = self._filtered(table, where)
        if order_field is not None:
            if order_form is not None:
                rows = [
                    row
                    for row in rows
                    if _utc_form((row.get("metadata") or {}).get(order_field))
                    == (order_form == "utc")
                ]
            # Mirror the real backend: ORDER BY metadata->>field DESC NULLS
            # LAST, id — then LIMIT/OFFSET. Sorting by id first and then
            # stable-sorting by the text reproduces that tiebreak.
            rows = sorted(rows, key=lambda row: row["id"])
            rows = sorted(
                rows,
                key=lambda row: _sql_text_key((row.get("metadata") or {}).get(order_field)),
                reverse=True,
            )
            if offset:
                rows = rows[offset:]
            if limit is not None:
                rows = rows[:limit]
        elif limit is not None or offset:
            # Mirror the real backend: ORDER BY id, then LIMIT/OFFSET.
            rows = sorted(rows, key=lambda row: row["id"])
            if offset:
                rows = rows[offset:]
            if limit is not None:
                rows = rows[:limit]
        out = []
        for row in rows:
            out.append(
                {
                    "id": row["id"],
                    # Match the real backend: NULL document becomes empty string
                    # via the SELECT NULL::text projection when with_document=False.
                    "document": row["document"] if with_document else "",
                    "metadata": row.get("metadata") or {},
                    "embedding": row.get("embedding") if with_embedding else None,
                    "distance": None,
                }
            )
        return out

    def delete_rows(self, table, *, ids=None, where=None):
        rows = self.tables.get(table, {"rows": {}})["rows"]
        if ids is not None:
            for doc_id in ids:
                rows.pop(doc_id, None)
            return
        for doc_id, row in list(rows.items()):
            if matches_where(row.get("metadata") or {}, where):
                rows.pop(doc_id, None)

    def count_rows(self, table):
        return len(self.tables.get(table, {"rows": {}})["rows"])

    def facet_counts(self, table, *, field, where=None, limit=1000):
        self.facet_calls.append((table, field, where, limit))
        counts: dict[str, int] = {}
        for row in self._filtered(table, where):
            meta = row.get("metadata") or {}
            value = meta.get(field)
            if value is None:
                continue
            key = str(value)
            counts[key] = counts.get(key, 0) + 1
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return dict(ordered[:limit])

    def drop_table(self, table):
        self.tables.pop(table, None)

    def close(self):
        return None


@pytest.fixture
def fake_pgvector(monkeypatch):
    import mempalace.backends.pgvector as pgvector

    _FakePgVectorClient.instances.clear()
    monkeypatch.setattr(pgvector, "_PgVectorClient", _FakePgVectorClient)
    monkeypatch.delenv("MEMPALACE_PGVECTOR_DSN", raising=False)
    monkeypatch.delenv("MEMPALACE_PGVECTOR_NAMESPACE", raising=False)
    monkeypatch.delenv("MEMPALACE_PGVECTOR_SHARED_NAMESPACE", raising=False)
    return _FakePgVectorClient


def _collection(tmp_path, name="drawers"):
    backend = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    return backend, backend.get_collection(palace=palace, collection_name=name, create=True)


def test_registry_exposes_pgvector():
    assert "pgvector" in available_backends()


def test_pgvector_add_query_filters_lexical_and_marker(tmp_path, fake_pgvector):
    backend, col = _collection(tmp_path)
    assert not os.path.isfile(tmp_path / "pgvector_backend.json")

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

    assert PgVectorBackend.detect(str(tmp_path))
    assert os.path.isfile(tmp_path / "pgvector_backend.json")
    assert col.count() == 3

    # Equality filter is pushed down (no local fallback); $in stays pushdown.
    result = col.query(
        query_embeddings=[[1, 0]],
        n_results=3,
        where={"wing": "project"},
        include=["documents", "metadatas", "distances", "embeddings"],
    )
    assert result.ids[0][0] == "a"
    assert set(result.ids[0]) == {"a", "b", "c"}
    assert result.embeddings[0][0] == pytest.approx([1.0, 0.0])

    hits = col.lexical_search(query="rareterm backend", n_results=2, where={"wing": "project"}).hits
    assert [hit.id for hit in hits] == ["b", "a"]

    backend.close_palace(str(tmp_path))
    with pytest.raises(Exception):
        col.count()


def test_pgvector_requires_explicit_embeddings(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    with pytest.raises(ValueError, match="explicit embeddings"):
        col.add(ids=["a"], documents=["no vector"], metadatas=[{}])


def test_pgvector_marker_not_written_when_first_write_fails(tmp_path, fake_pgvector, monkeypatch):
    _backend, col = _collection(tmp_path)
    fake_client = fake_pgvector.instances[0]

    def fail_upsert(*_args, **_kwargs):
        raise RuntimeError("pg unavailable")

    monkeypatch.setattr(fake_client, "upsert_rows", fail_upsert)

    with pytest.raises(RuntimeError):
        col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])

    assert not os.path.isfile(tmp_path / "pgvector_backend.json")


def test_pgvector_dimension_mismatch(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    with pytest.raises(DimensionMismatchError):
        col.upsert(ids=["b"], documents=["two"], metadatas=[{}], embeddings=[[1, 0, 0]])


def test_pgvector_add_rejects_duplicate_ids_in_same_batch(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    with pytest.raises(ValueError, match="unique"):
        col.add(
            ids=["a", "a"], documents=["x", "y"], metadatas=[{}, {}], embeddings=[[1, 0], [0, 1]]
        )


def test_pgvector_complex_filters_use_local_fallback(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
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

    # $or, $contains and comparisons must route to the local exact path and
    # still return the correct rows.
    or_hits = col.get(where={"$or": [{"wing": "x"}, {"wing": "z"}]})
    assert set(or_hits.ids) == {"a", "c"}

    contains = col.get(where={"tags": {"$contains": "sqlite"}})
    assert contains.ids == ["b"]

    ranked = col.query(query_embeddings=[[1, 0]], n_results=3, where={"rank": {"$gte": 2}})
    assert set(ranked.ids[0]) == {"b", "c"}


def test_pgvector_marker_participates_in_backend_mismatch(tmp_path, fake_pgvector):
    from mempalace.palace import resolve_backend_name

    _backend, col = _collection(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])

    assert resolve_backend_name(str(tmp_path)) == "pgvector"
    with pytest.raises(BackendMismatchError):
        resolve_backend_name(str(tmp_path), explicit="qdrant")


def test_pgvector_marker_rejects_target_change(tmp_path, fake_pgvector, monkeypatch):
    _backend, col = _collection(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])

    backend2 = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    with pytest.raises(BackendMismatchError):
        backend2.get_collection(
            palace=palace,
            collection_name="drawers",
            create=True,
            options={"dsn": "postgresql://other-host:5432/other"},
        )


def test_pgvector_rejects_pure_remote_palace(tmp_path, fake_pgvector):
    """No local_path means the marker (the only mismatch-protection anchor)
    cannot be written or validated, so the backend refuses rather than silently
    opening an unprotected table (RFC 001 isolation contract, PR #1679)."""
    backend = PgVectorBackend()
    palace = PalaceRef(id="tenant-remote", local_path=None, namespace="tenant-remote")
    with pytest.raises(BackendError, match="local palace path"):
        backend.get_collection(palace=palace, collection_name="drawers", create=True)


def test_pgvector_missing_table_after_marker_is_not_initialized(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    fake_pgvector.instances[0].drop_table(col._table)

    assert col.health().ok is False
    with pytest.raises(CollectionNotInitializedError):
        col.count()


def test_pgvector_cross_palace_isolation_conformance(tmp_path, fake_pgvector):
    """Shared per-PalaceRef.id isolation conformance (RFC 001 isolation contract)."""
    backend = PgVectorBackend()
    cols = []
    for label in ("alpha", "beta"):
        path = tmp_path / label
        ref = PalaceRef(id=str(path), local_path=str(path))
        cols.append(backend.get_collection(palace=ref, collection_name="drawers", create=True))
    # Same backend + same DSN → same client instance, distinct tables.
    assert cols[0]._table != cols[1]._table
    assert_partition_isolation(backend, cols[0], cols[1], embedding=[1.0, 0.0])


def test_pgvector_update_skips_missing_ids_conformance(tmp_path, fake_pgvector):
    backend = PgVectorBackend()
    ref = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col = backend.get_collection(palace=ref, collection_name="drawers", create=True)
    assert_update_skips_missing_ids(backend, col, embedding=[1.0, 0.0])


def test_pgvector_where_filters_conformance(tmp_path, fake_pgvector):
    backend = PgVectorBackend()
    ref = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col = backend.get_collection(palace=ref, collection_name="drawers", create=True)
    assert_where_filters_conform(backend, col, embedding=[1.0, 0.0])


def test_pgvector_write_batch_validated_conformance(tmp_path, fake_pgvector):
    backend = PgVectorBackend()
    ref = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col = backend.get_collection(palace=ref, collection_name="drawers", create=True)
    assert_write_batch_validated(backend, col, embedding=[1.0, 0.0], add_refuses_duplicates=True)


def test_pgvector_namespace_isolation_conformance(tmp_path, fake_pgvector):
    """Shared per-PalaceRef.namespace isolation conformance — pgvector advertises
    ``supports_namespace_isolation`` (RFC 001 isolation contract)."""
    assert "supports_namespace_isolation" in PgVectorBackend.capabilities
    backend = PgVectorBackend()
    ref_a = PalaceRef(
        id=str(tmp_path / "tenant-a"),
        local_path=str(tmp_path / "tenant-a"),
        namespace="tenant-a",
    )
    ref_b = PalaceRef(
        id=str(tmp_path / "tenant-b"),
        local_path=str(tmp_path / "tenant-b"),
        namespace="tenant-b",
    )
    col_a = backend.get_collection(palace=ref_a, collection_name="drawers", create=True)
    col_b = backend.get_collection(palace=ref_b, collection_name="drawers", create=True)
    # Mechanism: the namespace partitions the table name.
    assert col_a._table != col_b._table
    assert "tenant_a" in col_a._table and "tenant_b" in col_b._table
    # Behaviour: a record under one namespace is invisible under the other.
    assert_partition_isolation(backend, col_a, col_b, embedding=[1.0, 0.0])


def _shared_collection(backend, path, *, shared="fleet", namespace=None, name="drawers"):
    ref = PalaceRef(id=str(path), local_path=str(path), namespace=namespace)
    return backend.get_collection(
        palace=ref,
        collection_name=name,
        create=True,
        options={"shared_namespace": shared},
    )


def test_pgvector_table_name_unchanged_without_shared_namespace(tmp_path, fake_pgvector):
    """Default path: the table name is still mempalace_<palace-path-hash>_<collection>.

    Pinned literally so the backward-compatibility promise (existing palaces
    keep resolving their existing tables, no migration) cannot regress silently.
    """
    _backend, col = _collection(tmp_path)
    palace_hash = sha256(str(tmp_path).encode("utf-8")).hexdigest()[:16]
    assert col._table == f"mempalace_{palace_hash}_drawers"
    assert _PgVectorConfig.from_options().shared_namespace is None


def test_pgvector_shared_namespace_is_path_independent(tmp_path, fake_pgvector):
    """Two palace paths + one shared namespace resolve the SAME table.

    This is the fleet case: the same logical palace opened from
    /Users/... on a laptop and /srv/... on a server must not shard.
    """
    backend = PgVectorBackend()
    tables = [
        _shared_collection(backend, tmp_path / label)._table for label in ("node-a", "node-b")
    ]
    assert tables[0] == tables[1] == f"mempalace_{_shared_namespace_key('', 'fleet')}_drawers"
    # No component of the name is derived from the local path.
    for label in ("node-a", "node-b"):
        path = tmp_path / label
        assert sha256(str(path).encode("utf-8")).hexdigest()[:16] not in tables[0]


def test_pgvector_shared_namespace_shares_rows_across_paths(tmp_path, fake_pgvector):
    """Behaviour, not just naming: a row written from one path is readable from
    the other once both nodes declare the same shared namespace."""
    backend = PgVectorBackend()
    col_a = _shared_collection(backend, tmp_path / "node-a")
    col_b = _shared_collection(backend, tmp_path / "node-b")
    col_a.add(
        ids=["shared-1"],
        documents=["memory written by node a"],
        metadatas=[{"wing": "fleet"}],
        embeddings=[[1.0, 0.0]],
    )
    assert col_b.count() == 1
    assert col_b.get(ids=["shared-1"], include=["documents"]).documents == [
        "memory written by node a"
    ]


def test_pgvector_shared_namespace_separates_distinct_namespaces(tmp_path, fake_pgvector):
    """Different shared namespaces stay isolated even from one palace path."""
    backend = PgVectorBackend()
    col_a = _shared_collection(backend, tmp_path / "a", shared="fleet-one")
    col_b = _shared_collection(backend, tmp_path / "b", shared="fleet-two")
    assert col_a._table == f"mempalace_{_shared_namespace_key('', 'fleet_one')}_drawers"
    assert col_b._table == f"mempalace_{_shared_namespace_key('', 'fleet_two')}_drawers"
    assert_partition_isolation(backend, col_a, col_b, embedding=[1.0, 0.0])


def test_pgvector_shared_namespace_keeps_tenant_namespace_partition(tmp_path, fake_pgvector):
    """The fleet dimension is orthogonal to the tenant dimension: sharing tables
    across hosts must not merge two PalaceRef namespaces."""
    backend = PgVectorBackend()
    col_a = _shared_collection(backend, tmp_path / "a", namespace="tenant-a")
    col_b = _shared_collection(backend, tmp_path / "b", namespace="tenant-b")
    assert col_a._table == (
        f"mempalace_tenant_a_{_shared_namespace_key('tenant_a', 'fleet')}_drawers"
    )
    assert col_b._table == (
        f"mempalace_tenant_b_{_shared_namespace_key('tenant_b', 'fleet')}_drawers"
    )
    assert_partition_isolation(backend, col_a, col_b, embedding=[1.0, 0.0])


@pytest.mark.parametrize(
    "value",
    [
        "fleet",
        "Fleet",
        "FLEET",
        " fleet ",
        "fleet\n",
        "_fleet_",
        "-fleet-",
        "fleet/",
        ":fleet",
        "__fleet__",
    ],
)
def test_pgvector_shared_namespace_normalization_equivalences(value):
    """Case and separator spelling must not fork a fleet into two table sets."""
    assert _shared_namespace_slug(value) == "fleet"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("atk-fleet", "atk_fleet"),
        ("atk fleet", "atk_fleet"),
        ("atk.fleet", "atk_fleet"),
        ("atk/fleet", "atk_fleet"),
        ("atk:fleet", "atk_fleet"),
        ("ATK  Fleet", "atk_fleet"),
        # "_" folds like every other separator: a doubled underscore in one
        # node's config must not silently shard the fleet.
        ("atk__fleet", "atk_fleet"),
        ("atk-_fleet", "atk_fleet"),
        ("atk_-_fleet", "atk_fleet"),
        ("fleet2", "fleet2"),
        ("2fleet", "2fleet"),
    ],
)
def test_pgvector_shared_namespace_separators_fold(value, expected):
    assert _shared_namespace_slug(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "___",
        "---",
        '"fleet"',
        "fleet'; DROP TABLE mempalace_x; --",
        "fleet;drop",
        "flee\\t",
        "fleet\x00",
        "日本",
        "фліт",
        "🚀",
    ],
)
def test_pgvector_shared_namespace_rejects_unsafe_values(value):
    """Unsafe or empty-after-normalization values raise rather than being
    scrubbed: two nodes must never quietly agree (or disagree) by accident."""
    with pytest.raises(ValueError, match="pgvector_shared_namespace"):
        _shared_namespace_slug(value)


def test_pgvector_shared_namespace_rejects_non_string():
    with pytest.raises(ValueError, match="pgvector_shared_namespace"):
        _shared_namespace_slug(17)


def test_pgvector_shared_namespace_respects_identifier_limit(tmp_path, fake_pgvector):
    """A very long namespace stays inside Postgres' 63-byte identifier limit and
    stays deterministic (hash of the normalized value, not of anything local)."""
    long_one = "fleet-" + ("x" * 200)
    long_two = "fleet-" + ("y" * 200)
    slug = _shared_namespace_slug(long_one)
    assert len(slug) <= 48
    assert slug == _shared_namespace_slug(long_one.upper())
    assert slug != _shared_namespace_slug(long_two)

    backend = PgVectorBackend()
    col_a = _shared_collection(backend, tmp_path / "a", shared=long_one)
    col_b = _shared_collection(backend, tmp_path / "b", shared=long_one)
    col_c = _shared_collection(backend, tmp_path / "c", shared=long_two)
    assert len(col_a._table.encode("utf-8")) <= 63
    assert col_a._table == col_b._table
    assert col_a._table != col_c._table


def test_pgvector_shared_namespace_resolved_from_options_env_and_config(
    tmp_path, fake_pgvector, monkeypatch
):
    monkeypatch.setenv("MEMPALACE_PGVECTOR_SHARED_NAMESPACE", "Env-Fleet")
    assert _PgVectorConfig.from_options().shared_namespace == "env_fleet"
    # An explicit backend option wins over the environment.
    assert _PgVectorConfig.from_options({"shared_namespace": "opt-fleet"}).shared_namespace == (
        "opt_fleet"
    )
    # Blank settings are treated as unset, not as an invalid namespace.
    monkeypatch.setenv("MEMPALACE_PGVECTOR_SHARED_NAMESPACE", "   ")
    assert _PgVectorConfig.from_options().shared_namespace is None


def test_pgvector_shared_namespace_change_is_reported_as_target_mismatch(tmp_path, fake_pgvector):
    """Turning a shared namespace on for a palace that already has data points at
    different tables, so the marker must refuse rather than look empty."""
    _backend, col = _collection(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    marker = json.loads((tmp_path / "pgvector_backend.json").read_text(encoding="utf-8"))
    assert marker["pgvector"]["shared_namespace"] is None

    backend2 = PgVectorBackend()
    with pytest.raises(BackendMismatchError, match="table_prefix"):
        _shared_collection(backend2, tmp_path)


def test_pgvector_update_merges_documents_and_metadata(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b"],
        documents=["alpha", "beta"],
        metadatas=[{"wing": "x", "rank": 1}, {"wing": "y", "rank": 2}],
        embeddings=[[1, 0], [0, 1]],
    )
    col.update(ids=["a"], documents=["alpha-2"], metadatas=[{"rank": 9}])
    got = col.get(ids=["a"], include=["documents", "metadatas"])
    assert got.documents == ["alpha-2"]
    # merge keeps the untouched key and overrides the updated one.
    assert got.metadatas[0] == {"wing": "x", "rank": 9}
    # untouched row is unchanged.
    assert col.get(ids=["b"]).ids == ["b"]
    with pytest.raises(ValueError, match="at least one"):
        col.update(ids=["a"])


def test_pgvector_get_limit_offset_and_embeddings(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["alpha", "beta", "gamma"],
        metadatas=[{"wing": "x"}, {"wing": "x"}, {"wing": "x"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    page = col.get(where={"wing": "x"}, limit=1, offset=1, include=["documents", "embeddings"])
    assert len(page.ids) == 1
    assert page.embeddings is not None and len(page.embeddings[0]) == 2


def test_pgvector_get_unfiltered_page_pushes_limit_offset(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c", "d"],
        documents=["da", "db", "dc", "dd"],
        metadatas=[{"wing": "x"}, {"wing": "x"}, {"wing": "x"}, {"wing": "x"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5], [0.2, 0.8]],
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get(limit=2, offset=1, include=["metadatas"])

    # An unfiltered page is pushed to SQL as LIMIT/OFFSET instead of fetching
    # the whole table and slicing in Python (the O(rows x pages) path).
    assert client.scroll_calls == [
        {"where": None, "limit": 2, "offset": 1, "with_document": True, "order_field": None}
    ]
    # ORDER BY id, then OFFSET 1 LIMIT 2 -> b, c.
    assert page.ids == ["b", "c"]


def test_pgvector_get_filtered_page_stays_on_full_scan(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["da", "db", "dc"],
        metadatas=[{"wing": "x"}, {"wing": "y"}, {"wing": "x"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get(where={"wing": "x"}, limit=1, offset=1, include=["metadatas"])

    # A filtered get keeps the full-scan path (no LIMIT/OFFSET pushed) so the
    # exact matches_where re-filter runs before pagination.
    assert client.scroll_calls == [
        {
            "where": {"wing": "x"},
            "limit": None,
            "offset": None,
            "with_document": True,
            "order_field": None,
        }
    ]
    assert page.ids == ["c"]


def test_pgvector_get_offset_only_and_limit_only_push(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c", "d"],
        documents=["da", "db", "dc", "dd"],
        metadatas=[{"wing": "x"}] * 4,
        embeddings=[[1, 0], [0, 1], [0.5, 0.5], [0.2, 0.8]],
    )
    client = fake_pgvector.instances[0]

    # offset-only (limit=None) is pushed.
    client.scroll_calls.clear()
    page = col.get(offset=2, include=["metadatas"])
    assert client.scroll_calls == [
        {"where": None, "limit": None, "offset": 2, "with_document": True, "order_field": None}
    ]
    assert page.ids == ["c", "d"]

    # limit-only (offset=None) is pushed.
    client.scroll_calls.clear()
    page = col.get(limit=2, include=["metadatas"])
    assert client.scroll_calls == [
        {"where": None, "limit": 2, "offset": None, "with_document": True, "order_field": None}
    ]
    assert page.ids == ["a", "b"]


def test_pgvector_get_negative_bounds_use_python_slice(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["da", "db", "dc"],
        metadatas=[{"wing": "x"}] * 3,
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    # A negative offset must not reach SQL (OFFSET -1 would error); it falls
    # through to the unchanged full-scan + Python-slice path.
    page = col.get(offset=-1, include=["metadatas"])
    assert client.scroll_calls == [
        {"where": None, "limit": None, "offset": None, "with_document": True, "order_field": None}
    ]
    assert page.ids == ["c"]


def test_pgvector_get_pages_tile_without_overlap(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c", "d", "e"],
        documents=["da", "db", "dc", "dd", "de"],
        metadatas=[{"wing": "x"}] * 5,
        embeddings=[[1, 0], [0, 1], [0.5, 0.5], [0.2, 0.8], [0.3, 0.7]],
    )
    # Consecutive pages tile the whole table exactly once, in stable id order.
    p1 = col.get(limit=2, offset=0, include=["metadatas"]).ids
    p2 = col.get(limit=2, offset=2, include=["metadatas"]).ids
    p3 = col.get(limit=2, offset=4, include=["metadatas"]).ids
    assert p1 == ["a", "b"]
    assert p2 == ["c", "d"]
    assert p3 == ["e"]
    assert p1 + p2 + p3 == ["a", "b", "c", "d", "e"]


def test_pgvector_get_all_metadata_skips_document_column(tmp_path, fake_pgvector):
    """The metadata-only fast path must NOT pull document text over the wire.

    Default base ``get_all_metadata`` pages through ``get(include=["metadatas"])``,
    which used to route here via scroll_rows with documents always selected — the
    "separate follow-up" #1840 flagged. This override calls scroll_rows with
    with_document=False so the SELECT projects NULL into the document slot,
    dropping per-row payload for remote (TLS over WAN) clients where status
    otherwise dominates wall time.
    """
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["doc_a", "doc_b", "doc_c"],
        metadatas=[
            {"wing": "p", "room": "backend"},
            {"wing": "p", "room": "frontend"},
            {"wing": "q", "room": "backend"},
        ],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    metas = col.get_all_metadata()

    # Exactly one scroll, with_document=False (no document text on the wire).
    assert client.scroll_calls == [
        {"where": None, "limit": None, "offset": None, "with_document": False, "order_field": None}
    ]
    # Returns just the metadata dicts (full set, any order — sort by wing+room for stability).
    metas_sorted = sorted(metas, key=lambda m: (m["wing"], m["room"]))
    assert metas_sorted == [
        {"wing": "p", "room": "backend"},
        {"wing": "p", "room": "frontend"},
        {"wing": "q", "room": "backend"},
    ]


def test_pgvector_get_all_metadata_filtered_uses_fast_path(tmp_path, fake_pgvector):
    """Filtered get_all_metadata uses the single-pass metadata-only fast path.

    ``matches_where`` only reads ``metadata``, so we keep ``with_document=False``
    and apply the post-filter locally on the metadata dicts. SQL pushdown still
    happens when the filter is pushdownable; the local ``matches_where`` re-runs
    for array/object semantics #1840's filtered path required.
    """
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["doc_a", "doc_b", "doc_c"],
        metadatas=[{"wing": "x"}, {"wing": "y"}, {"wing": "x"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    metas = col.get_all_metadata(where={"wing": "x"})

    # Exactly one scroll with with_document=False — pushdown forwards the
    # equality filter to SQL; no document text on the wire.
    assert client.scroll_calls == [
        {
            "where": {"wing": "x"},
            "limit": None,
            "offset": None,
            "with_document": False,
            "order_field": None,
        }
    ]
    assert sorted(metas, key=lambda m: m["wing"]) == [{"wing": "x"}, {"wing": "x"}]


def _fill_for_recency(col):
    col.add(
        ids=["old", "new", "middle", "undated"],
        documents=["oldest drawer", "newest drawer", "middle drawer", "undated drawer"],
        metadatas=[
            {"wing": "x", "filed_at": "2024-01-01T00:00:00Z"},
            {"wing": "y", "filed_at": "2026-08-06T00:00:00Z"},
            {"wing": "x", "filed_at": "2025-05-05T00:00:00Z"},
            {"wing": "x"},
        ],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5], [0.2, 0.8]],
    )


def test_pgvector_advertises_recency_order_capability():
    assert "supports_recency_order" in PgVectorBackend.capabilities


def test_pgvector_get_recent_orders_newest_first_in_sql(tmp_path, fake_pgvector):
    """The ordering is pushed into the scan, so no full table comes back."""
    _backend, col = _collection(tmp_path)
    _fill_for_recency(col)
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(limit=2)

    assert page.ids == ["new", "middle"]
    assert page.documents == ["newest drawer", "middle drawer"]
    # One scan per timestamp form, ordered and limited by the database — not
    # a full fetch + slice.
    assert client.scroll_calls == [
        {
            "where": None,
            "limit": 2,
            "offset": None,
            "with_document": True,
            "order_field": "filed_at",
            "order_form": "utc",
        },
        {
            "where": None,
            "limit": 2,
            "offset": None,
            "with_document": True,
            "order_field": "filed_at",
            "order_form": "other",
        },
    ]


def test_pgvector_get_recent_sorts_missing_field_last(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    _fill_for_recency(col)
    assert col.get_recent(limit=10).ids == ["new", "middle", "old", "undated"]


@pytest.mark.parametrize("where", [None, {"$or": [{"wing": "x"}, {"wing": "y"}]}])
def test_pgvector_get_recent_merges_naive_local_and_utc_by_instant(
    tmp_path, fake_pgvector, monkeypatch, where
):
    """In UTC+9 an older writer's naive 10:00-10:40 values sort above a UTC
    value 8h10m newer as text; the newest record must still come first."""
    from datetime import timedelta, timezone

    from mempalace import timeutil

    monkeypatch.setattr(timeutil, "_LOCAL_TZ", timezone(timedelta(hours=9)))
    _backend, col = _collection(tmp_path)
    ids = [f"legacy_{i}" for i in range(5)] + ["utc_new"]
    stamps = [f"2026-10-02T10:{i}0:00" for i in range(5)] + ["2026-10-02T09:50:00.000000+00:00"]
    col.add(
        ids=ids,
        documents=[f"drawer {i}" for i in ids],
        metadatas=[{"wing": "x", "filed_at": stamp} for stamp in stamps],
        embeddings=[[1, 0]] * len(ids),
    )

    assert col.get_recent(limit=5, where=where).ids == [
        "utc_new",
        "legacy_4",
        "legacy_3",
        "legacy_2",
        "legacy_1",
    ]


def test_pgvector_get_recent_pushes_down_equality_filter(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    _fill_for_recency(col)
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(limit=10, where={"wing": "x"})

    assert page.ids == ["middle", "old", "undated"]
    assert client.scroll_calls == [
        {
            "where": {"wing": "x"},
            "limit": 10,
            "offset": None,
            "with_document": True,
            "order_field": "filed_at",
            "order_form": "utc",
        },
        {
            "where": {"wing": "x"},
            "limit": 10,
            "offset": None,
            "with_document": True,
            "order_field": "filed_at",
            "order_form": "other",
        },
    ]


def test_pgvector_get_recent_local_filter_still_orders(tmp_path, fake_pgvector):
    """A filter pgvector cannot push exactly falls back to the local post-filter."""
    _backend, col = _collection(tmp_path)
    _fill_for_recency(col)
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(limit=2, where={"$or": [{"wing": "x"}, {"wing": "y"}]})

    assert page.ids == ["new", "middle"]
    # The predicate cannot ride along, but the ORDER BY and the LIMIT still
    # do: one bounded page per timestamp form, not a fetch of the whole table.
    assert client.scroll_calls == [
        {
            "where": None,
            "limit": 500,
            "offset": None,
            "with_document": True,
            "order_field": "filed_at",
            "order_form": "utc",
        },
        {
            "where": None,
            "limit": 500,
            "offset": None,
            "with_document": True,
            "order_field": "filed_at",
            "order_form": "other",
        },
    ]


def test_pgvector_get_recent_local_filter_does_not_fetch_whole_table(tmp_path, fake_pgvector):
    """Reviewer scenario from #2168: 800 rows, an $or filter, limit=5.

    The predicate is not pushdown-safe, so it is evaluated in Python — but the
    scan that feeds it must still be bounded. Before the fix this issued one
    LIMIT-less scroll and dragged all 800 rows over the wire to keep 5.
    """
    _backend, col = _collection(tmp_path)
    rows = 800
    col.add(
        ids=[f"d{i:04d}" for i in range(rows)],
        documents=[f"drawer {i}" for i in range(rows)],
        # Every row matches the $or, so the first page already answers it.
        metadatas=[
            {"wing": "w1" if i % 2 else "w2", "filed_at": f"2026-01-01T00:00:{i % 60:02d}Z"}
            for i in range(rows)
        ],
        embeddings=[[1, 0]] * rows,
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(limit=5, where={"$or": [{"wing": "w1"}, {"wing": "w2"}]})

    assert len(page.ids) == 5
    # Every scroll carries a SQL LIMIT, and each timestamp form's walk
    # requests a small multiple of the answer rather than the whole table.
    assert client.scroll_calls, "expected at least one scroll"
    assert all(call["limit"] is not None for call in client.scroll_calls)
    for form in ("utc", "other"):
        walk = [call for call in client.scroll_calls if call["order_form"] == form]
        # One page suffices when the filter is not selective.
        assert len(walk) == 1
        assert walk[0]["limit"] < rows


def test_pgvector_get_recent_local_filter_pages_until_enough_match(tmp_path, fake_pgvector):
    """A selective filter walks further, still newest-first and still bounded."""
    _backend, col = _collection(tmp_path)
    rows = 1200
    # Only the 3 oldest rows match, so the walk has to reach the far end.
    col.add(
        ids=[f"d{i:04d}" for i in range(rows)],
        documents=[f"drawer {i}" for i in range(rows)],
        metadatas=[
            {"wing": "hit" if i < 3 else "miss", "filed_at": f"2026-01-01T00:00:00.{i:06d}Z"}
            for i in range(rows)
        ],
        embeddings=[[1, 0]] * rows,
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(limit=5, where={"$or": [{"wing": "hit"}, {"wing": "nobody"}]})

    # Newest-first among the matches: d0002 was filed after d0001 after d0000.
    assert page.ids == ["d0002", "d0001", "d0000"]
    # Paged, every page bounded, and OFFSET advances rather than re-reading.
    utc_walk = [call for call in client.scroll_calls if call["order_form"] == "utc"]
    assert [call["limit"] for call in utc_walk] == [500, 500, 500]
    assert [call["offset"] for call in utc_walk] == [None, 500, 1000]


def test_pgvector_get_recent_local_filter_caps_pathological_scan(
    tmp_path, fake_pgvector, monkeypatch
):
    """A filter matching nothing stops at the row cap instead of walking on."""
    monkeypatch.setattr(pgvector_module, "_RECENT_SCAN_ROW_CAP", 20)
    monkeypatch.setattr(pgvector_module, "_RECENT_SCAN_PAGE_MIN", 10)
    _backend, col = _collection(tmp_path)
    rows = 100
    col.add(
        ids=[f"d{i:04d}" for i in range(rows)],
        documents=[f"drawer {i}" for i in range(rows)],
        metadatas=[
            {"wing": "miss", "filed_at": f"2026-01-01T00:00:{i % 60:02d}Z"} for i in range(rows)
        ],
        embeddings=[[1, 0]] * rows,
    )
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(limit=5, where={"$or": [{"wing": "nope"}, {"wing": "nada"}]})

    assert page.ids == []
    # Two pages of 10 == the cap, then it stops. Not 100 rows.
    utc_walk = [call for call in client.scroll_calls if call["order_form"] == "utc"]
    assert sum(call["limit"] for call in utc_walk) == 20


def test_pgvector_get_recent_local_filter_dedupes_rows_shifted_by_a_write(
    tmp_path, fake_pgvector, monkeypatch
):
    """A row pushed across a page boundary by a concurrent insert is not returned twice.

    OFFSET paging is only stable while the table is. Inserting a row that
    sorts newer than the page boundary shifts everything below it down by one,
    so the next OFFSET re-serves the last row of the previous page. The ``id``
    dedupe is what keeps that out of the result.
    """
    # Force pages smaller than the limit so there is a boundary to shift across.
    monkeypatch.setattr(pgvector_module, "_RECENT_SCAN_PAGE_MIN", 2)
    monkeypatch.setattr(pgvector_module, "_RECENT_SCAN_PAGE_MAX", 2)
    _backend, col = _collection(tmp_path)
    col.add(
        ids=[f"d{i}" for i in range(6)],
        documents=[f"drawer {i}" for i in range(6)],
        metadatas=[{"wing": "hit", "filed_at": f"2026-01-0{i + 1}T00:00:00Z"} for i in range(6)],
        embeddings=[[1, 0]] * 6,
    )
    client = fake_pgvector.instances[0]

    real_scroll_rows = client.scroll_rows
    inserted = {"done": False}

    def _scroll_and_insert(table, **kwargs):
        rows = real_scroll_rows(table, **kwargs)
        if not inserted["done"]:
            inserted["done"] = True
            # Newest of all, so every page below shifts down by one row.
            col.add(
                ids=["intruder"],
                documents=["filed mid-scan"],
                metadatas=[{"wing": "hit", "filed_at": "2026-12-31T00:00:00Z"}],
                embeddings=[[1, 0]],
            )
        return rows

    monkeypatch.setattr(client, "scroll_rows", _scroll_and_insert)

    page = col.get_recent(limit=6, where={"$or": [{"wing": "hit"}, {"wing": "nobody"}]})

    assert len(page.ids) == len(set(page.ids)), page.ids
    # Still newest-first over whatever the shifting scan managed to see.
    assert page.ids[0] == "d5"


def test_pgvector_get_recent_local_filter_projects_out_document(tmp_path, fake_pgvector):
    """The post-filter reads only metadata, so unrequested documents stay off the wire."""
    _backend, col = _collection(tmp_path)
    _fill_for_recency(col)
    client = fake_pgvector.instances[0]
    client.scroll_calls.clear()

    page = col.get_recent(
        limit=2, where={"$or": [{"wing": "x"}, {"wing": "y"}]}, include=["metadatas"]
    )

    assert page.ids == ["new", "middle"]
    assert page.documents == []
    assert all(call["with_document"] is False for call in client.scroll_calls)


def test_pgvector_get_recent_honours_include_and_zero_limit(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    _fill_for_recency(col)
    page = col.get_recent(limit=1, include=["metadatas"])
    assert page.ids == ["new"]
    assert page.documents == []
    assert page.metadatas == [{"wing": "y", "filed_at": "2026-08-06T00:00:00Z"}]
    assert col.get_recent(limit=0).ids == []


def test_pgvector_get_recent_custom_order_field(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b"],
        documents=["written first", "written second"],
        metadatas=[
            {"filed_at": "2026-01-01T00:00:00Z", "authored_at": "2020-01-01T00:00:00Z"},
            {"filed_at": "2025-01-01T00:00:00Z", "authored_at": "2024-01-01T00:00:00Z"},
        ],
        embeddings=[[1, 0], [0, 1]],
    )
    assert col.get_recent(limit=2, order_field="authored_at").ids == ["b", "a"]


def test_pgvector_id_lookup_uses_the_primary_key():
    """``get(ids=...)`` is a primary-key fetch, not a scan of the table.

    ``id`` is the primary key, so ``id = ANY(%s)`` is an index lookup. The
    unfiltered ``WHERE TRUE`` form is what used to read every row.
    """
    captured = {}

    class _Recorder(_PgVectorClient):
        def __init__(self):
            self._config = None

        def _execute(self, sql, params=None, *, fetch=False, many=False):
            captured["sql"] = sql
            captured["params"] = params
            return []

    _Recorder().scroll_rows("tbl", ids=["b", "a"])

    assert "id = ANY(%s)" in captured["sql"]
    assert captured["params"] == [["b", "a"]]

    captured.clear()
    assert _Recorder().scroll_rows("tbl", ids=[]) == []
    assert captured == {}

    _Recorder().scroll_rows("tbl", where={"wing": "x"}, ids=["b"])
    assert "metadata @>" in captured["sql"]
    assert "id = ANY(%s)" in captured["sql"]
    assert captured["params"][-1] == ["b"]


def test_pgvector_get_by_id_reads_only_the_requested_ids(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["alpha", "beta", "gamma"],
        metadatas=[{"wing": "x"}, {"wing": "y"}, {"wing": "x"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    client = fake_pgvector.instances[0]
    client.id_lookups.clear()

    got = col.get(ids=["b"], include=["documents"])

    assert got.ids == ["b"]
    assert got.documents == ["beta"]
    assert client.id_lookups == [["b"]]


def test_pgvector_scroll_rows_sql_orders_by_metadata_field():
    """The generated SQL orders on the metadata key, with NULLS LAST and an id tiebreak."""
    captured = {}

    class _Recorder(_PgVectorClient):
        def __init__(self):  # no connection
            self._config = None

        def _execute(self, sql, params=None, *, fetch=False, many=False):
            captured["sql"] = sql
            captured["params"] = params
            return []

    _Recorder().scroll_rows("tbl", limit=5, order_field="filed_at")

    assert "ORDER BY metadata->>%s DESC NULLS LAST, id" in captured["sql"]
    assert "LIMIT %s" in captured["sql"]
    # Positional binding order matches the SQL text order: order key, then limit.
    assert captured["params"] == ["filed_at", 5]


def test_pgvector_delete_by_where_pushdown_and_local(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(
        ids=["a", "b", "c"],
        documents=["alpha", "beta", "gamma"],
        metadatas=[{"wing": "x"}, {"wing": "y"}, {"wing": "z"}],
        embeddings=[[1, 0], [0, 1], [0.5, 0.5]],
    )
    # pushdown equality delete
    col.delete(where={"wing": "y"})
    assert set(col.get().ids) == {"a", "c"}
    # local-fallback delete ($or routes through the exact path)
    col.delete(where={"$or": [{"wing": "x"}, {"wing": "z"}]})
    assert col.count() == 0


def test_pgvector_query_dimension_mismatch_against_known_dim(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.add(ids=["a"], documents=["alpha"], metadatas=[{}], embeddings=[[1, 0]])
    with pytest.raises(DimensionMismatchError):
        col.query(query_embeddings=[[1, 0, 0]], n_results=1)


def test_pgvector_get_collection_positional_and_palace_path_forms(tmp_path, fake_pgvector):
    backend = PgVectorBackend()
    col = backend.get_collection(str(tmp_path / "p1"), "drawers", create=True)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    assert col.count() == 1
    col2 = backend.get_collection(
        palace_path=str(tmp_path / "p2"), collection_name="drawers", create=True
    )
    col2.upsert(ids=["b"], documents=["two"], metadatas=[{}], embeddings=[[1, 0]])
    assert col2.count() == 1
    assert col._table != col2._table


def test_pgvector_health_and_delete_collection(tmp_path, fake_pgvector):
    backend = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    assert col.health().ok is True
    assert backend.health(palace).ok is True
    backend.delete_collection(str(tmp_path), "drawers")
    assert col.health().ok is False


def test_pgvector_close_marks_backend_closed(tmp_path, fake_pgvector):
    backend = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    col = backend.get_collection(palace=palace, collection_name="drawers", create=True)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    backend.close()
    with pytest.raises(BackendError):
        backend.get_collection(palace=palace, collection_name="drawers", create=True)


def test_pgvector_marker_unreadable_raises_mismatch(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.upsert(ids=["a"], documents=["one"], metadatas=[{}], embeddings=[[1, 0]])
    marker = tmp_path / "pgvector_backend.json"
    marker.write_text("{ not json", encoding="utf-8")
    backend2 = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path))
    with pytest.raises(BackendMismatchError):
        backend2.get_collection(palace=palace, collection_name="drawers", create=True)


def test_pgvector_dsn_resolved_from_env(tmp_path, fake_pgvector, monkeypatch):
    from mempalace.backends.pgvector import _PgVectorConfig

    monkeypatch.setenv("MEMPALACE_PGVECTOR_DSN", "postgresql://example:5432/memdb")
    monkeypatch.setenv("MEMPALACE_PGVECTOR_NAMESPACE", "team-a")
    config = _PgVectorConfig.from_options()
    assert config.dsn == "postgresql://example:5432/memdb"
    assert config.namespace == "team-a"


def test_palace_wrapper_embeds_for_pgvector(tmp_path, monkeypatch, fake_pgvector):
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace import palace

    monkeypatch.setattr(
        embedding_wrapper, "_embed_texts", lambda texts, **_kwargs: [[1.0, 0.0] for _ in texts]
    )
    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", "pgvector")
    monkeypatch.setenv("MEMPALACE_BACKEND", "pgvector")

    col = palace.get_collection(str(tmp_path), "mempalace_drawers", create=True)
    col.add(documents=["wrapped pgvector document"], ids=["wrapped"], metadatas=[{"wing": "w"}])
    result = col.query(query_texts=["wrapped"], n_results=1)
    assert result.ids == [["wrapped"]]


def test_pgvector_live_roundtrip_when_enabled(tmp_path):
    live_url = os.environ.get("MEMPALACE_PGVECTOR_LIVE_URL")
    if not live_url:
        pytest.skip("set MEMPALACE_PGVECTOR_LIVE_URL to run live Postgres pgvector test")

    backend = PgVectorBackend()
    palace = PalaceRef(id=str(tmp_path), local_path=str(tmp_path), namespace="livetest")
    col = backend.get_collection(
        palace=palace,
        collection_name="drawers",
        create=True,
        options={"dsn": live_url},
    )
    try:
        col.upsert(
            ids=["live-a", "live-b"],
            documents=["rareterm live pgvector backend", "other live document"],
            metadatas=[{"wing": "live", "rank": 2}, {"wing": "other", "rank": 1}],
            embeddings=[[1.0, 0.0], [0.0, 1.0]],
        )
        assert PgVectorBackend.detect(str(tmp_path))
        assert col.count() == 2

        result = col.query(query_embeddings=[[1.0, 0.0]], n_results=2, where={"wing": "live"})
        assert result.ids == [["live-a"]]

        hits = col.lexical_search(query="rareterm", n_results=1).hits
        assert hits and hits[0].id == "live-a"

        col.delete(ids=["live-a"])
        assert col.get(ids=["live-a"]).ids == []

        # Reopen the existing table in a fresh backend and write another
        # same-dimension vector. This exercises table_dimension() against a
        # live vector(n) column — a regression guard for reading the dimension
        # off the raw atttypmod (which is not the bare n) and falsely raising
        # DimensionMismatchError on reopen.
        backend.close()
        backend = PgVectorBackend()
        reopened = backend.get_collection(
            palace=palace,
            collection_name="drawers",
            create=False,
            options={"dsn": live_url},
        )
        reopened.upsert(
            ids=["live-c"],
            documents=["third live document"],
            metadatas=[{"wing": "live", "rank": 3}],
            embeddings=[[0.5, 0.5]],
        )
        assert reopened.count() == 2
    finally:
        try:
            backend.delete_collection(str(tmp_path), "drawers")
        except Exception:
            pass
        backend.close()


def test_client_concurrent_first_connect_single_connection(monkeypatch):
    """Two threads racing ``_execute`` through the first ``_connect`` must end
    up on one shared connection.

    The barrier inside the fake ``psycopg.connect`` releases immediately only
    when both threads pass the ``self._conn is None`` check together: the
    broken interleaving, which created two connections, leaked the loser, and
    ran the threads on different connections. With ``_connect`` under
    ``self._lock`` the second thread blocks on the lock, the winner's barrier
    times out, and the loser reuses the winner's connection.
    """
    created = []
    barrier = threading.Barrier(2)

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            return None

        def executemany(self, sql, params=None):
            return None

        def fetchall(self):
            return [(1,)]

    class _FakeConn:
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _FakeCursor()

        def commit(self):
            return None

        def rollback(self):
            return None

        def close(self):
            self.closed = True

    fake_psycopg = types.ModuleType("psycopg")

    def racing_connect(dsn):
        try:
            barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass
        conn = _FakeConn()
        created.append(conn)
        return conn

    fake_psycopg.connect = racing_connect
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    errors = []

    def run_query():
        try:
            client.ping()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run_query, daemon=True) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not any(t.is_alive() for t in threads)
    assert errors == []
    assert len(created) == 1
    assert client._conn is created[0]

    client.close()
    assert created[0].closed


def test_client_execute_after_close_raises(monkeypatch):
    """``close()`` is terminal: a stale client reference must get an error
    instead of silently reconnecting and leaking a session nobody closes."""
    created = []

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            return None

        def fetchall(self):
            return [(1,)]

    class _FakeConn:
        def __init__(self):
            self.closed = False

        def cursor(self):
            return _FakeCursor()

        def commit(self):
            return None

        def close(self):
            self.closed = True

    fake_psycopg = types.ModuleType("psycopg")

    def fake_connect(dsn):
        conn = _FakeConn()
        created.append(conn)
        return conn

    fake_psycopg.connect = fake_connect
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    client.ping()
    assert len(created) == 1

    client.close()
    assert created[0].closed

    with pytest.raises(BackendError, match="closed"):
        client.ping()
    assert len(created) == 1


class _FakeUpsertCursor:
    """Captures the params bound by ``upsert_rows`` -> ``_execute(many=True)``."""

    def __init__(self, captured):
        self._captured = captured

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        return None

    def executemany(self, sql, params=None):
        self._captured.extend(params or [])

    def fetchall(self):
        return []


class _FakeUpsertConn:
    def __init__(self, captured):
        self._captured = captured

    def cursor(self):
        return _FakeUpsertCursor(self._captured)

    def commit(self):
        return None

    def rollback(self):
        return None

    def close(self):
        return None


def _fake_upsert_client(monkeypatch):
    """Install a fake psycopg whose connection captures bound params, and return
    ``(client, captured)`` for driving the real ``upsert_rows`` write path."""
    captured = []
    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = lambda *args, **kwargs: _FakeUpsertConn(captured)
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    return client, captured


def test_pgvector_upsert_escapes_nul_bytes(monkeypatch):
    """A NUL in a document is stored as a reversible escape, not deleted.

    Postgres text cannot hold NUL. The id is rejected instead of rewritten.
    The document and metadata values round-trip through the same escape
    every backend uses. Chroma does not keep the raw byte either.
    """
    from mempalace.stored_text import FLAG, StoredTextError, decode_record

    client, captured = _fake_upsert_client(monkeypatch)
    with pytest.raises(StoredTextError):
        client.upsert_rows(
            "drawers",
            [
                {
                    "id": "draw\x00er",
                    "document": "before\x00after",
                    "metadata": {},
                    "embedding": [1.0, 0.0],
                }
            ],
        )

    client.upsert_rows(
        "drawers",
        [
            {
                "id": "drawer",
                "document": "before\x00after",
                "metadata": {"good": "v\x00w", "nested": ["a\x00b", 7]},
                "embedding": [1.0, 0.0],
                "updated_at": "2026-06-20T00:00:00Z",
            }
        ],
    )
    row_id, document, metadata_json = captured[0][0], captured[0][1], captured[0][2]
    for field in (row_id, document, metadata_json):
        assert "\x00" not in field
        field.encode("utf-8")
    assert row_id == "drawer"
    assert json.loads(metadata_json)[FLAG] == 1
    doc, meta = decode_record(document, json.loads(metadata_json))
    assert doc == "before\x00after"
    assert meta == {"good": "v\x00w", "nested": ["a\x00b", 7]}


def test_pgvector_upsert_escapes_lone_surrogates(monkeypatch):
    """A lone surrogate is escaped, not replaced with U+FFFD, and ids are rejected."""
    from mempalace.stored_text import StoredTextError, decode_record

    hi, lo, s4, s5 = (chr(c) for c in (0xD800, 0xDFFF, 0xDCA1, 0xDC00))
    client, captured = _fake_upsert_client(monkeypatch)
    with pytest.raises(StoredTextError):
        client.upsert_rows(
            "drawers",
            [{"id": f"draw{hi}er", "document": "x", "metadata": {}, "embedding": [1.0, 0.0]}],
        )
    client.upsert_rows(
        "drawers",
        [
            {
                "id": "drawer",
                "document": f"before{lo}after",
                "metadata": {"good": f"v{s4}w", "nested": [f"a{s5}b", 7]},
                "embedding": [1.0, 0.0],
                "updated_at": "2026-06-20T00:00:00Z",
            }
        ],
    )
    row_id, document, metadata_json = captured[0][0], captured[0][1], captured[0][2]
    for field in (row_id, document, metadata_json):
        field.encode("utf-8")
        assert lo not in field and s4 not in field and s5 not in field
    doc, meta = decode_record(document, json.loads(metadata_json))
    assert doc == f"before{lo}after"
    assert meta["good"] == f"v{s4}w"
    assert meta["nested"] == [f"a{s5}b", 7]


def test_pgvector_upsert_escapes_nul_and_surrogate_together(monkeypatch):
    """One row can carry both a NUL and a lone surrogate and still round-trip."""
    from mempalace.stored_text import decode_record

    sur = chr(0xD800)
    client, captured = _fake_upsert_client(monkeypatch)
    client.upsert_rows(
        "drawers",
        [
            {
                "id": "drawer",
                "document": f"doc\x00{sur}y",
                "metadata": {"key": f"v\x00{sur}", "nested": [f"a\x00{sur}b", 7]},
                "embedding": [1.0, 0.0],
                "updated_at": "2026-06-20T00:00:00Z",
            }
        ],
    )
    document, metadata_json = captured[0][1], captured[0][2]
    for field in (document, metadata_json):
        assert "\x00" not in field
        assert sur not in field
        field.encode("utf-8")
    doc, meta = decode_record(document, json.loads(metadata_json))
    assert doc == f"doc\x00{sur}y"
    assert meta["key"] == f"v\x00{sur}"
    assert meta["nested"] == [f"a\x00{sur}b", 7]


def test_pgvector_write_uses_the_shared_escape_not_a_replacement_character():
    """The pgvector docstring used to claim Chroma stores NUL verbatim.

    Both backends now escape it. ``strip_lone_surrogates`` is not the write path.
    """
    from mempalace.stored_text import decode_record, encode_record

    original = f"v{chr(0xD800)}w\x00"
    stored, meta = encode_record(original, None)
    stored.encode("utf-8")
    assert "\x00" not in stored
    assert chr(0xD800) not in stored
    assert chr(0xFFFD) not in stored
    assert decode_record(stored, meta) == (original, {})


def test_pgvector_backend_advertises_supports_metadata_facets():
    assert "supports_metadata_facets" in PgVectorBackend.capabilities


def test_pgvector_facet_counts(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.upsert(
        ids=["1", "2", "3", "4"],
        documents=["a", "b", "c", "d"],
        metadatas=[
            {"wing": "alpha"},
            {"wing": "alpha"},
            {"wing": "beta"},
            {"wing": "gamma"},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0], [1, 0]],
    )
    assert col.facet_counts("wing") == {
        "alpha": 2,
        "beta": 1,
        "gamma": 1,
    }


def test_pgvector_facet_counts_where(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    col.upsert(
        ids=["1", "2", "3"],
        documents=["a", "b", "c"],
        metadatas=[
            {"wing": "engineering", "room": "backend"},
            {"wing": "engineering", "room": "frontend"},
            {"wing": "design", "room": "ux"},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0]],
    )
    assert col.facet_counts("room", where={"wing": "engineering"}) == {
        "backend": 1,
        "frontend": 1,
    }


def test_pgvector_facet_counts_rejects_local_filters(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    with pytest.raises(UnsupportedCapabilityError):
        col.facet_counts(
            "room",
            where={"$or": [{"wing": "a"}, {"wing": "b"}]},
        )


def test_pgvector_facet_counts_ignores_missing_metadata(tmp_path, fake_pgvector):
    """Rows without the faceted field are excluded — mcp_server reconciles them
    into the ``unknown`` bucket via ``count(*) - sum(facet_values)``. Mirrors
    Qdrant's facet semantics."""
    _backend, col = _collection(tmp_path)
    col.upsert(
        ids=["1", "2", "3"],
        documents=["a", "b", "c"],
        metadatas=[
            {"wing": "alpha"},
            {"wing": "beta"},
            {},
        ],
        embeddings=[[1, 0], [1, 0], [1, 0]],
    )
    assert col.facet_counts("wing") == {"alpha": 1, "beta": 1}


def test_pgvector_facet_counts_empty_collection(tmp_path, fake_pgvector):
    """An empty/unmaterialized collection returns ``{}`` rather than raising —
    matches Qdrant; gives ``mempalace_status`` a clean zero-state path."""
    _backend, col = _collection(tmp_path)
    assert col.facet_counts("wing") == {}


def test_pgvector_facet_counts_passes_filter_to_sql_layer(tmp_path, fake_pgvector):
    """Pushdown filters reach the SQL layer (proves the where path goes through
    ``_where_to_sql``, not the local ``matches_where`` post-filter)."""
    _backend, col = _collection(tmp_path)
    col.upsert(
        ids=["1"],
        documents=["doc"],
        metadatas=[{"wing": "engineering", "room": "backend"}],
        embeddings=[[1, 0]],
    )
    col.facet_counts("room", where={"wing": "engineering"})
    client = fake_pgvector.instances[0]
    assert len(client.facet_calls) == 1
    _table, field, where, _limit = client.facet_calls[0]
    assert field == "room"
    assert where == {"wing": "engineering"}


def _one_database(monkeypatch):
    """Make the fake client behave like ONE Postgres server.

    The stock fake gives every ``_PgVectorConfig`` its own private table store,
    so two configurations whose table *names* collide still cannot see each
    other's rows. That hides exactly the class of bug these tests exist to
    catch, so share the store the way a real server does.
    """
    store: dict = {}
    original_init = _FakePgVectorClient.__init__

    def _init(self, config):
        original_init(self, config)
        self.tables = store

    monkeypatch.setattr(_FakePgVectorClient, "__init__", _init)
    return store


def test_pgvector_shared_namespace_cannot_smear_into_tenant_namespace(
    tmp_path, fake_pgvector, monkeypatch
):
    """The prefix is ``_``-joined and both namespace segments are variable
    length, so ``acme`` + ``prod_fleet`` and ``acme_prod`` + ``fleet`` spell the
    same readable prefix. They must still resolve to different tables: this is
    the isolation boundary the backend advertises with
    ``supports_namespace_isolation``, and a silent merge here is a cross-tenant
    read, not just a shared palace.
    """
    _one_database(monkeypatch)
    backend = PgVectorBackend()
    col_a = _shared_collection(backend, tmp_path / "a", namespace="acme", shared="prod-fleet")
    col_b = _shared_collection(backend, tmp_path / "b", namespace="acme-prod", shared="fleet")
    assert col_a._table != col_b._table
    assert_partition_isolation(backend, col_a, col_b, embedding=[1.0, 0.0])


def test_pgvector_shared_namespace_cannot_hijack_a_default_palace(
    tmp_path, fake_pgvector, monkeypatch
):
    """A shared namespace occupies the slot a palace-path hash normally fills.
    Spelling one as a palace hash must not resolve to that palace's tables.
    """
    _one_database(monkeypatch)
    backend = PgVectorBackend()
    victim = tmp_path / "victim"
    victim.mkdir()
    victim_hash = sha256(str(victim).encode("utf-8")).hexdigest()[:16]
    col_victim = backend.get_collection(
        palace=PalaceRef(id=str(victim), local_path=str(victim)),
        collection_name="drawers",
        create=True,
    )
    col_other = _shared_collection(backend, tmp_path / "other", shared=victim_hash)
    assert col_other._table != col_victim._table
    assert_partition_isolation(backend, col_victim, col_other, embedding=[1.0, 0.0])


def test_pgvector_shared_namespace_underscore_spelling_does_not_shard(
    tmp_path, fake_pgvector, monkeypatch
):
    """``atk-fleet``, ``atk__fleet`` and ``atk fleet`` are one fleet.

    Folding ``-`` but not ``_`` meant a doubled underscore on one node silently
    produced a private table set, which is the failure this setting exists to
    prevent.
    """
    _one_database(monkeypatch)
    backend = PgVectorBackend()
    tables = {
        spelling: _shared_collection(backend, tmp_path / str(index), shared=spelling)._table
        for index, spelling in enumerate(("atk-fleet", "atk__fleet", "atk fleet", "ATK--Fleet"))
    }
    assert len(set(tables.values())) == 1, tables


class _DropOnceCursor:
    """Raises a server-drop error on the first execute, then succeeds."""

    def __init__(self, conn, exc_factory):
        self._conn = conn
        self._exc_factory = exc_factory

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        if self._conn.should_drop:
            self._conn.should_drop = False
            self._conn.closed = True
            raise self._exc_factory()
        return None

    def executemany(self, sql, params=None):
        return self.execute(sql, params)

    def fetchall(self):
        return [(1,)]


class _DropOnceConn:
    def __init__(self, exc_factory, drop=False):
        self.closed = False
        self.broken = False
        self.should_drop = drop
        self._exc_factory = exc_factory
        self.rolled_back = 0

    def cursor(self):
        return _DropOnceCursor(self, self._exc_factory)

    def commit(self):
        return None

    def rollback(self):
        self.rolled_back += 1

    def close(self):
        self.closed = True


def _install_fake_psycopg(monkeypatch, conns):
    """Serve ``conns`` in order from a fake ``psycopg.connect``."""
    import sys
    import types

    handed_out = []
    fake_psycopg = types.ModuleType("psycopg")

    def fake_connect(dsn):
        conn = conns[len(handed_out)]
        handed_out.append(conn)
        return conn

    fake_psycopg.connect = fake_connect
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    return handed_out


class _AdminShutdown(Exception):
    """Stand-in for psycopg's 57P01 (``terminating connection ...``)."""

    sqlstate = "57P01"


class _UniqueViolation(Exception):
    """Stand-in for a statement-level failure that leaves the connection usable."""

    sqlstate = "23505"


def test_execute_retries_once_after_admin_shutdown(monkeypatch):
    """A Postgres restart kills the pooled connection; the next query must not
    surface it. Retry on a fresh connection instead (#57P01)."""
    from mempalace.backends.pgvector import _PgVectorClient, _PgVectorConfig

    dropped = _DropOnceConn(_AdminShutdown, drop=True)
    fresh = _DropOnceConn(_AdminShutdown, drop=False)
    handed_out = _install_fake_psycopg(monkeypatch, [dropped, fresh])

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    assert client._execute("SELECT 1", fetch=True) == [(1,)]

    assert len(handed_out) == 2, "expected a reconnect after the drop"
    assert dropped.closed, "stale connection should be discarded"
    assert client._conn is fresh


def test_execute_retries_when_handle_is_closed_without_sqlstate(monkeypatch):
    """A mid-query TCP drop arrives with no SQLSTATE; the closed handle is the
    only signal, and it must still trigger the retry."""
    from mempalace.backends.pgvector import _PgVectorClient, _PgVectorConfig

    class _BareDropError(Exception):
        pass

    dropped = _DropOnceConn(_BareDropError, drop=True)
    fresh = _DropOnceConn(_BareDropError, drop=False)
    handed_out = _install_fake_psycopg(monkeypatch, [dropped, fresh])

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    assert client._execute("SELECT 1", fetch=True) == [(1,)]
    assert len(handed_out) == 2


def test_execute_does_not_retry_statement_level_errors(monkeypatch):
    """A constraint violation leaves the connection usable. Retrying would run
    the same failing statement twice; it must propagate on the first attempt."""
    from mempalace.backends.pgvector import _PgVectorClient, _PgVectorConfig

    class _AliveConn(_DropOnceConn):
        def cursor(self):
            class _Cur:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def execute(self, sql, params=None):
                    raise _UniqueViolation("duplicate key")

                def fetchall(self):  # pragma: no cover - never reached
                    return []

            return _Cur()

    conn = _AliveConn(_UniqueViolation)
    handed_out = _install_fake_psycopg(monkeypatch, [conn])

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    with pytest.raises(BackendError, match="pgvector query failed"):
        client._execute("INSERT ...")

    assert len(handed_out) == 1, "a live connection must not be discarded"
    assert conn.rolled_back == 1
    assert not conn.closed


@pytest.mark.parametrize("sqlstate", ["57014", "57000"])
def test_execute_does_not_retry_a_cancelled_statement(monkeypatch, sqlstate):
    """``statement_timeout`` and ``pg_cancel_backend()`` raise 57014 (and the
    generic 57000 is likewise statement-level); the session survives both.
    Only the ``57P`` codes end the connection, so a cancel must propagate on the
    first attempt instead of reconnecting and running the statement again."""
    from mempalace.backends.pgvector import _PgVectorClient, _PgVectorConfig

    class _QueryCanceled(Exception):
        pass

    _QueryCanceled.sqlstate = sqlstate

    class _CancelConn(_DropOnceConn):
        def cursor(self):
            class _Cur:
                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

                def execute(self, sql, params=None):
                    raise _QueryCanceled("canceling statement due to statement timeout")

                def fetchall(self):  # pragma: no cover - never reached
                    return []

            return _Cur()

    conn = _CancelConn(_QueryCanceled)
    handed_out = _install_fake_psycopg(monkeypatch, [conn, _DropOnceConn(_QueryCanceled)])

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    with pytest.raises(BackendError, match="statement timeout") as excinfo:
        client._execute("SELECT pg_sleep(2)", fetch=True)

    assert "after reconnect" not in str(excinfo.value)
    assert len(handed_out) == 1, "a cancelled statement must not trigger a reconnect"
    assert client._conn is conn
    assert not conn.closed


def test_execute_surfaces_a_second_drop_as_backend_error(monkeypatch):
    """Two drops in a row is a real outage, not a stale pooled handle. It must
    reach the caller as the BackendError they already handle."""
    from mempalace.backends.pgvector import _PgVectorClient, _PgVectorConfig

    first = _DropOnceConn(_AdminShutdown, drop=True)
    second = _DropOnceConn(_AdminShutdown, drop=True)
    handed_out = _install_fake_psycopg(monkeypatch, [first, second])

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    with pytest.raises(BackendError, match="after reconnect"):
        client._execute("SELECT 1", fetch=True)

    assert len(handed_out) == 2, "exactly one retry, no retry storm"


def test_execute_retry_covers_executemany(monkeypatch):
    """``upsert_rows`` goes through ``many=True``; the retry must cover it too."""
    from mempalace.backends.pgvector import _PgVectorClient, _PgVectorConfig

    dropped = _DropOnceConn(_AdminShutdown, drop=True)
    fresh = _DropOnceConn(_AdminShutdown, drop=False)
    handed_out = _install_fake_psycopg(monkeypatch, [dropped, fresh])

    client = _PgVectorClient(_PgVectorConfig(dsn="postgresql://localhost/unused", namespace=None))
    client._execute("INSERT ...", [(1,), (2,)], many=True)
    assert len(handed_out) == 2


# ---------------------------------------------------------------------------
# Lexical filter pushdown
# ---------------------------------------------------------------------------

# Words whose lowercase form differs between Python and a Postgres locale, and
# text the server never holds as it was written.
_LEXICAL_DOCUMENTS = {
    "sigma": "\u039f\u0394\u039f\u03a3 \u0391\u0398\u0397\u039d\u0391",
    "sigma_dot": "\u039f\u0394\u039f\u03a3.x",
    "french": "\u00c9COLE et caf\u00e9",
    "dotted_i": "SK\u0130 resort",
    "capital_i": "INDEX file",
    "kelvin": "300 \u212aelvin",
    "angstrom": "one \u212bngstrom",
    "russian": "\u0421\u0415\u0420\u0412\u0415\u0420 down",
    "chinese": "\u8bb0\u5fc6\u5bab\u6bbf\u7b14\u8bb0 alpha",
    "japanese": "\u6771\u4eac\u3067\u4f1a\u8b70",
    "arabic": "\u0642\u0635\u0631 \u0627\u0644\u0630\u0627\u0643\u0631\u0629",
    "nul": "ab\x00cd \udc80 efgh",
    "under": "def foo_bar(): pass",
    "path": "open /etc/nginx/nginx.conf",
    "plain": "alpha beta alpha",
    "none": "nothing here",
}


def _lexical_hits(col, query, n_results=10, where=None):
    hits = col.lexical_search(query=query, n_results=n_results, where=where).hits
    return [(hit.id, hit.score) for hit in hits]


def _add_lexical_documents(col):
    ids = list(_LEXICAL_DOCUMENTS)
    col.add(
        ids=ids,
        documents=[_LEXICAL_DOCUMENTS[doc_id] for doc_id in ids],
        metadatas=[{"wing": "even" if i % 2 == 0 else "odd", "n": i} for i in range(len(ids))],
        embeddings=[[1, 0] for _ in ids],
    )


def test_token_pattern_finds_every_cased_character():
    """The pattern accepts each character that lowers to one of the token's."""
    for code in range(sys.maxunicode + 1):
        if chr(code).lower() == chr(code):
            continue
        for document in (f"ab{chr(code)}cd", f"ab{chr(code)}"):
            for token in tokenize(document):
                assert re.search(_token_pattern([token], _PYTHON_FORMS), document), (
                    hex(code),
                    token,
                )


@pytest.mark.parametrize("document", _LEXICAL_DOCUMENTS.values())
def test_token_pattern_finds_the_document_of_each_token(document):
    for token in tokenize(document):
        assert re.search(_token_pattern(["zzz", token], _PYTHON_FORMS), document), token


def test_token_pattern_finds_no_other_document():
    """A pattern that accepts too much costs no hit, only the whole saving."""
    pattern = _token_pattern(["alpha", "x_1"], _PYTHON_FORMS)
    assert pattern == "[Aa][Ll][Pp][Hh][Aa]|[Xx]_1"
    found = [key for key, text in _LEXICAL_DOCUMENTS.items() if re.search(pattern, text)]
    assert found == ["chinese", "plain"]


def test_lexical_search_fetches_only_rows_that_hold_a_token(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    _add_lexical_documents(col)
    client = fake_pgvector.instances[-1]
    for query, fetched in [("alpha", ["chinese", "plain"]), ("kelvin", ["kelvin"]), ("absent", [])]:
        assert [doc_id for doc_id, _ in sorted(_lexical_hits(col, query))] == fetched
        assert client.lexical_fetched[-1] == fetched


def test_lexical_search_with_the_filter_equals_a_full_read(tmp_path, fake_pgvector):
    _backend, col = _collection(tmp_path)
    _add_lexical_documents(col)
    client = fake_pgvector.instances[-1]
    for where in (None, {"wing": "odd"}, {"wing": {"$ne": "odd"}}):
        for document in _LEXICAL_DOCUMENTS.values():
            for n_results in (1, 3, 50):
                expected = _full_read(col, document.lower(), n_results, where)
                client.scroll_calls.clear()
                assert _lexical_hits(col, document.lower(), n_results, where) == expected
                assert client.scroll_calls == [], "the filter is under test, not the full read"


def test_equal_scores_come_in_the_order_of_their_ids(tmp_path, fake_pgvector):
    """However the server hands out the rows, and with a full read too."""
    _backend, col = _collection(tmp_path)
    ids = ["z", "a", *(f"m{i * 7 % 40:02d}" for i in range(40))]
    col.add(
        ids=ids,
        documents=["alpha beta"] * len(ids),
        metadatas=[{}] * len(ids),
        embeddings=[[1, 0]] * len(ids),
    )
    client = fake_pgvector.instances[-1]
    stored = client.tables[col._table]
    for with_counts in (True, False):
        client.token_counts = with_counts
        for _ in range(2):
            stored["rows"] = dict(reversed(stored["rows"].items()))
            for n_results in (1, 2, 20, 41, 42, 100):
                hits = _lexical_hits(col, "alpha", n_results)
                assert [doc_id for doc_id, _ in hits] == sorted(ids)[:n_results]


@pytest.mark.parametrize(
    "where",
    [
        {"$or": [{"wing": "odd"}, {"wing": "even"}]},
        {"n": 3},
        {"n": {"$ne": 1}},
        {"missing": None},
        {"wing": {"$in": ["odd", None]}},
        {"wing": ["odd"]},
        {"wing": {"$eq": ["odd"]}},
        {"wing": {"$ne": ["odd"]}},
        {"wing": {"$in": [["odd"]]}},
        {"wing": {"$nin": ["even", ["odd"]]}},
        {"wing": {"$in": ("odd",)}},
        {"wing": {"$nin": "oddly"}},
        {"wing": {"$eq": {"a": "odd"}}},
        {"wing": {"$in": [{"a": "odd"}]}},
        {"$and": [{"wing": "odd"}, {"wing": {"$ne": ["even"]}}]},
        {"wing": {"$ne": True}},
        {"wing": {"$ne": 1.5}},
        {"wing": {"$ne": None}},
        {"wing": {"$ne": "od\x00d"}},
    ],
)
def test_lexical_search_reads_all_rows_for_a_filter_sql_may_answer_differently(
    tmp_path, fake_pgvector, where
):
    _backend, col = _collection(tmp_path)
    _add_lexical_documents(col)
    client = fake_pgvector.instances[-1]
    hits = _lexical_hits(col, "alpha", where=where)
    assert client.lexical_calls == []
    assert hits == _full_read(col, "alpha", where=where)


@pytest.mark.parametrize("error", [BackendError("statement timeout"), ValueError("bad row")])
def test_lexical_search_reads_all_rows_without_columns_or_after_an_error(
    tmp_path, fake_pgvector, error
):
    _backend, col = _collection(tmp_path)
    _add_lexical_documents(col)
    client = fake_pgvector.instances[-1]
    expected = _lexical_hits(col, "alpha")
    assert [doc_id for doc_id, _ in expected] == ["plain", "chinese"]
    assert client.lexical_calls != []

    client.token_counts = False
    client.lexical_calls.clear()
    assert _lexical_hits(col, "alpha") == expected
    assert client.lexical_calls == []

    def fail(*args, **kwargs):
        raise error

    client.token_counts = True
    client.lexical_candidates = fail
    assert _lexical_hits(col, "alpha") == expected


def test_lexical_search_edge_cases(tmp_path, fake_pgvector):
    backend, col = _collection(tmp_path)
    assert _lexical_hits(col, "alpha") == []  # no table yet
    _add_lexical_documents(col)
    client = fake_pgvector.instances[-1]
    assert _lexical_hits(col, "! ?") == []
    assert client.lexical_calls == []
    with pytest.raises(UnsupportedFilterError):
        col.lexical_search(query="alpha", where={"wing": {"$regex": "x"}})
    client.drop_table(col._table)
    for query in ("alpha", "!"):
        with pytest.raises(CollectionNotInitializedError):
            col.lexical_search(query=query)


def test_case_forms_include_the_letters_of_the_server():
    """The trigram index files a document under the server's lowercase letters."""
    forms = _case_forms({"I": "\u0131", "\u0130": "i\u0307", "\u3042": "\u3044"})
    assert sorted(forms["i"]) == sorted("[iI\u0130\u0131]")
    assert sorted(forms["\u03c2"]) == sorted(forms["\u03c3"]) == sorted("[\u03a3\u03c3\u03c2]")
    # A letter only the server lowers: this Python may not know it as a capital.
    assert forms["\u3042"] == "[\u3042\u3044]"
    # The server lowers its own answer again, so the index cannot look it up.
    assert _case_forms({"\u038f": "\u03cf", "\u03cf": "\u03d7"})["\u03ce"] == "."


def test_client_asks_the_server_for_its_letters_once():
    client = _SqlClient(lambda sql, params: [("I", "\u0131")])
    assert "\u0131" in client.case_forms()["i"]
    client.case_forms()
    assert len(client.statements) == 1


class _SqlClient(_PgVectorClient):
    """The real client with a scripted server: records statements, answers from ``answer``."""

    def __init__(self, answer=lambda sql, params: []):
        super().__init__(_PgVectorConfig(dsn="postgresql://localhost/unused"))
        self.answer = answer
        self.statements: list = []

    def _execute(self, sql, params=None, *, fetch=False, many=False):
        self.statements.append((sql, params))
        return self.answer(sql, params)


_NUL_DOCUMENT = "ab\x00cd \udc80 efgh"  # 3 tokens; its stored form would give 5
_NUL_STORED = "\x01mpesc:ab\\0cd \\uDC80 efgh"


def _row_to_write(document=_NUL_DOCUMENT):
    return {"id": "a", "document": document, "metadata": {}, "embedding": [1.0, 0.0]}


def _counted_for(stored, flag=""):
    """What a count of the stored text ``stored`` is made for."""
    return f"{unicodedata.unidata_version} {md5(stored.encode()).hexdigest()}{flag}"


def test_upsert_counts_the_tokens_of_the_text_a_read_returns():
    client = _SqlClient(lambda sql, params: [(3,)])
    client.upsert_rows("t", [_row_to_write(), _row_to_write("alpha beta")])
    sql, [escaped, plain] = client.statements[-1]
    assert escaped[1] == _NUL_STORED
    assert escaped[5:] == (3, _counted_for(_NUL_STORED, "1")), "the checksum is of the column"
    assert plain[5:] == (2, _counted_for("alpha beta"))
    assert "token_count_v1 = EXCLUDED.token_count_v1" in sql
    assert "document_checksum" not in sql, "only the server writes it"


def test_a_count_names_the_unicode_tables_it_was_made_with():
    """Python 3.10 and 3.12 find 1 and 2 tokens in "alpha " + "\\U00011f04" * 2."""
    page = [("a", "alpha", {}, "checksum")]
    client = _SqlClient(lambda sql, params: page if sql.startswith("SELECT id") else [])
    client.lexical_candidates("t", tokens=["alpha"], where=None)
    client.answer = lambda sql, params: (
        page if sql.startswith("SELECT id") and params[0] == "" else []
    )
    client.count_tokens("t")
    client.answer = lambda sql, params: [(0,)]
    client.uncounted_rows("t")
    stamped = [sql for sql, _ in client.statements if "token_count_v1" in sql]
    assert len(stamped) == 5
    assert all(f"'{unicodedata.unidata_version} ' || " in sql for sql in stamped)


def test_upsert_sees_columns_that_another_process_added():
    """Whether a table has the columns is asked each time, never remembered."""
    present = [(0,)]
    client = _SqlClient(lambda sql, params: present)
    client.upsert_rows("t", [_row_to_write()])
    sql, [bound] = client.statements[-1]
    assert "token_count" not in sql and len(bound) == 5
    present[0] = (3,)
    client.upsert_rows("t", [_row_to_write()])
    sql, [bound] = client.statements[-1]
    assert "token_count_v1_for" in sql and len(bound) == 7


@pytest.mark.parametrize("refused", ["pg_attribute", "token_count_v1"])
def test_upsert_writes_without_counts_when_they_are_refused(refused):
    def answer(sql, params):
        if refused in sql:
            raise BackendError("permission denied")
        return [(3,)]

    client = _SqlClient(answer)
    client.upsert_rows("t", [_row_to_write()])
    sql, [bound] = client.statements[-1]
    assert sql.startswith("INSERT") and "token_count" not in sql
    assert bound[:2] == ("a", _NUL_STORED) and len(bound) == 5


def test_upsert_reports_an_error_that_is_not_about_the_counts():
    def answer(sql, params):
        if sql.startswith("INSERT"):
            raise BackendError("disk full")
        return [(3,)]

    with pytest.raises(BackendError, match="disk full"):
        _SqlClient(answer).upsert_rows("t", [_row_to_write()])


def test_lexical_candidates_only_filters_and_counts_what_the_server_did_not():
    records = [
        (None, None, None, 9, 40),
        ("a", "alpha", {}, 1, None),
        ("b", _NUL_STORED, {"_mempalace_escaped": 1}, 0, None),
    ]
    client = _SqlClient(lambda sql, params: records if "UNION" in sql else [])
    rows, size, total = client.lexical_candidates("t", tokens=["alpha"], where={"wing": "w"})
    assert [(row["id"], row["document"]) for row in rows] == [("a", "alpha"), ("b", _NUL_DOCUMENT)]
    assert (size, total) == (9, 40 + 3)
    sql, params = client.statements[-1]
    assert "LIMIT" not in sql and "ORDER BY" not in sql
    wing = '{"wing":"w"}'
    assert params == [wing, wing, "[Aa][Ll][Pp][Hh][Aa]", wing]


def test_prepare_lexical_changes_nothing_when_nothing_is_missing():
    def answer(sql, params):
        if "pg_attribute" in sql:
            return [(3,)]
        return [(1,)] if "pg_indexes" in sql else []

    client = _SqlClient(answer)
    assert client.prepare_lexical("t") == {
        "columns_added": False,
        "rows_counted": 0,
        "index_created": False,
    }
    assert all(sql.startswith("SELECT") for sql, _ in client.statements)


def test_prepare_lexical_adds_what_is_missing_and_counts_decoded_text():
    pages = [[("a", _NUL_STORED, {"_mempalace_escaped": 1}, "77"), ("b", "alpha", {}, "78")]]

    def answer(sql, params):
        if sql.startswith("SELECT id"):
            return pages.pop() if pages else []
        if "UPDATE" in sql:
            return [(1,)]  # the other row was changed or held by a writer meanwhile
        return [(0,)] if "pg_attribute" in sql else []

    client = _SqlClient(answer)
    assert client.prepare_lexical("t") == {
        "columns_added": True,
        "rows_counted": 1,
        "index_created": True,
    }
    [(sql, params)] = [entry for entry in client.statements if "UPDATE" in entry[0]]
    assert params == [["a", "b"], [3, 1], ["77", "78"]]
    assert "document_checksum = checksum" in sql and "SKIP LOCKED" in sql


def test_create_table_works_where_the_trigram_extension_is_refused():
    def answer(sql, params):
        if "pg_trgm" in sql:
            raise BackendError("permission denied to create extension")
        return []

    client = _SqlClient(answer)
    client.create_table("t", 2)
    altered = [sql for sql, _ in client.statements if sql.startswith("ALTER TABLE")]
    assert "token_count_v1 integer" in altered[0]
    assert client.create_lexical_index("t") is False


@pytest.mark.parametrize("refused", ["pg_attribute", "SELECT md5", "ALTER TABLE"])
def test_create_table_works_where_the_count_columns_are_refused(refused):
    """An old server has no generated columns, and one in FIPS mode no md5."""

    def answer(sql, params):
        if refused in sql:
            raise BackendError("refused")
        return []

    client = _SqlClient(answer)
    client.create_table("t", 2)
    assert [sql for sql, _ in client.statements if sql.startswith("CREATE TABLE")]
    assert not [sql for sql, _ in client.statements if sql.startswith("CREATE INDEX")]
    if refused == "SELECT md5":
        assert not [sql for sql, _ in client.statements if sql.startswith("ALTER")]


def test_first_write_to_an_older_table_changes_no_schema():
    """An existing table is prepared by ``run_maintenance("lexical")`` only."""

    def answer(sql, params):
        if "information_schema.tables" in sql:
            return [(1,)]
        if "format_type" in sql:
            return [("vector(2)",)]
        return [(0,)] if "pg_attribute" in sql else []

    client = _SqlClient(answer)
    backend = PgVectorBackend()
    backend._write_marker = lambda palace, config: None
    col = pgvector_module.PgVectorCollection(
        backend=backend,
        client=client,
        config=client._config,
        palace=PalaceRef(id="p", local_path="p"),
        collection_name="drawers",
        table="t",
    )
    col.upsert(ids=["a"], documents=["alpha"], metadatas=[{}], embeddings=[[1, 0]])
    assert not [
        sql for sql, _ in client.statements if sql.startswith(("ALTER", "CREATE", "UPDATE"))
    ]
