import datetime
import logging
import os
import pickle
import shutil
import sqlite3
import threading
from contextlib import closing
from pathlib import Path

import chromadb
import pytest

from mempalace.backends import (
    CollectionNotInitializedError,
    GetResult,
    PalaceNotFoundError,
    PalaceRef,
    QueryResult,
    UnsupportedFilterError,
    available_backends,
    chroma as chroma_module,
    chroma_sqlite,
    get_backend,
)
from mempalace.backends.chroma import (
    _CORRUPT_SUFFIX,
    _DRIFT_SUFFIX,
    _HNSW_METADATA_STABILITY_ATTEMPTS,
    _HNSW_METADATA_STABILITY_DELAY_SECONDS,
    _HNSW_MISSING_METADATA_DATA_FLOOR,
    ChromaBackend,
    ChromaCollection,
    _fix_blob_seq_ids,
    _fix_missing_collection_type,
    _load_hnsw_metadata_stable,
    _pin_hnsw_threads,
    _segment_appears_healthy,
    quarantine_invalid_hnsw_metadata,
    quarantine_stale_hnsw,
)

# embeddinggemma-300m Matryoshka truncation (first 384 of 768 dims).
_TEST_EMBED_DIM = 384


class _FakeCollection:
    """Stand-in for a chromadb.Collection returning raw chroma-shaped dicts."""

    def __init__(self, query_response=None, get_response=None, count_value=7):
        self.calls = []
        self._query_response = query_response or {
            "ids": [["a", "b"]],
            "documents": [["da", "db"]],
            "metadatas": [[{"wing": "w1"}, {"wing": "w2"}]],
            "distances": [[0.1, 0.2]],
        }
        self._get_response = get_response or {
            "ids": ["a"],
            "documents": ["da"],
            "metadatas": [{"wing": "w1"}],
        }
        self._count_value = count_value

    def add(self, **kwargs):
        self.calls.append(("add", kwargs))

    def upsert(self, **kwargs):
        self.calls.append(("upsert", kwargs))

    def update(self, **kwargs):
        self.calls.append(("update", kwargs))

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        return self._query_response

    def get(self, **kwargs):
        self.calls.append(("get", kwargs))
        return self._get_response

    def delete(self, **kwargs):
        self.calls.append(("delete", kwargs))

    def count(self):
        self.calls.append(("count", {}))
        return self._count_value


def test_chroma_collection_returns_typed_query_result():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)

    result = collection.query(query_texts=["q"])

    assert isinstance(result, QueryResult)
    assert result.ids == [["a", "b"]]
    assert result.documents == [["da", "db"]]
    assert result.metadatas == [[{"wing": "w1"}, {"wing": "w2"}]]
    assert result.distances == [[0.1, 0.2]]
    assert result.embeddings is None


def test_chroma_collection_returns_typed_get_result():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)

    result = collection.get(where={"wing": "w1"})

    assert isinstance(result, GetResult)
    assert result.ids == ["a"]
    assert result.documents == ["da"]
    assert result.metadatas == [{"wing": "w1"}]


def test_query_result_empty_preserves_outer_dimension():
    empty = QueryResult.empty(num_queries=2)
    assert empty.ids == [[], []]
    assert empty.documents == [[], []]
    assert empty.distances == [[], []]
    assert empty.embeddings is None


def test_typed_results_support_dict_compat_access():
    """Transitional compat shim per base.py — retained until callers migrate to attrs."""
    result = GetResult(ids=["a"], documents=["da"], metadatas=[{"w": 1}])
    assert result["ids"] == ["a"]
    assert result.get("documents") == ["da"]
    assert result.get("missing", "default") == "default"
    assert "ids" in result
    assert "missing" not in result


def test_chroma_collection_query_empty_result_preserves_outer_shape():
    fake = _FakeCollection(
        query_response={"ids": [], "documents": [], "metadatas": [], "distances": []}
    )
    collection = ChromaCollection(fake)

    result = collection.query(query_texts=["q1", "q2"])
    assert result.ids == [[], []]
    assert result.documents == [[], []]
    assert result.distances == [[], []]


def test_chroma_collection_rejects_unknown_where_operator():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)

    with pytest.raises(UnsupportedFilterError):
        collection.query(query_texts=["q"], where={"$regex": "foo"})


def test_chroma_collection_delegates_writes():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)

    collection.add(documents=["d"], ids=["1"], metadatas=[{"wing": "w"}])
    collection.upsert(documents=["u"], ids=["2"], metadatas=[{"room": "r"}])
    collection.delete(ids=["1"])
    assert collection.count() == 7

    kinds = [call[0] for call in fake.calls]
    assert kinds == ["add", "upsert", "delete", "count"]


def test_chroma_clients_are_opened_with_telemetry_disabled(monkeypatch, tmp_path):
    """Both client paths must say anonymized_telemetry=False explicitly (GHSA-8h77)."""
    seen = []

    def fake_client(path, settings=None, **kwargs):
        seen.append(settings)
        return object()

    monkeypatch.setattr(chroma_module.chromadb, "PersistentClient", fake_client)
    monkeypatch.setattr(
        chroma_module.ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda p: None)
    )

    ChromaBackend()._client(str(tmp_path))
    ChromaBackend.make_client(str(tmp_path))

    assert len(seen) == 2, f"expected both client paths to open one client each, got {len(seen)}"
    for settings in seen:
        assert settings is not None, "client opened without explicit Settings"
        assert settings.anonymized_telemetry is False


def test_chroma_telemetry_env_default_is_off():
    """Importing mempalace opts out for any chromadb client in the process."""
    import os

    from chromadb.config import Settings

    import mempalace  # noqa: F401  (import for its side effects)

    assert os.environ.get("ANONYMIZED_TELEMETRY") == "False"
    assert Settings().anonymized_telemetry is False


def test_registry_exposes_chroma_by_default():
    names = available_backends()
    assert "chroma" in names
    assert isinstance(get_backend("chroma"), ChromaBackend)


def test_registry_unknown_backend_raises():
    with pytest.raises(KeyError):
        get_backend("no-such-backend-exists")


def test_registry_unknown_backend_names_the_resolved_config_file(tmp_path, monkeypatch):
    from mempalace.backends.registry import BackendUnavailableError

    config_dir = tmp_path / "xdg" / "mempalace"
    monkeypatch.setenv("MEMPALACE_CONFIG_DIR", str(config_dir))

    with pytest.raises(BackendUnavailableError) as excinfo:
        get_backend("no-such-backend-exists")

    assert str(config_dir / "config.json") in excinfo.value.args[0]


def test_resolve_backend_priority_order(tmp_path):
    from mempalace.backends import resolve_backend_for_palace

    # explicit kwarg wins over everything
    assert resolve_backend_for_palace(explicit="pg", config_value="lance") == "pg"
    # config value wins over env / default
    assert resolve_backend_for_palace(config_value="lance", env_value="qdrant") == "lance"
    # env wins over default
    assert resolve_backend_for_palace(env_value="qdrant", default="chroma") == "qdrant"
    # falls back to default
    assert resolve_backend_for_palace() == "chroma"


def test_chroma_detect_matches_palace_with_sqlite_header(tmp_path):
    """A real SQLite database at ``<path>/chroma.sqlite3`` registers as chroma.

    Uses ``sqlite3.connect`` + a write so the SQLite magic header is actually
    on disk — the only thing detection looks at.
    """
    db_path = tmp_path / "chroma.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE detect_smoke(x)")
    conn.commit()
    conn.close()
    assert ChromaBackend.detect(str(tmp_path)) is True
    assert ChromaBackend.detect(str(tmp_path.parent)) is False


def test_chroma_detect_rejects_empty_chroma_sqlite(tmp_path):
    """A 0-byte ``chroma.sqlite3`` is not a chroma palace (closes #1893).

    Bare ``sqlite3.connect()`` against a missing path leaves a 0-byte file
    behind because the SQLite header is written on the first statement, not
    on connect. Detection must reject that artifact so it cannot trip
    ``BackendMismatchError`` against a real non-chroma backend marker in the
    same directory.
    """
    (tmp_path / "chroma.sqlite3").write_bytes(b"")
    assert ChromaBackend.detect(str(tmp_path)) is False


def test_chroma_detect_rejects_non_sqlite_file(tmp_path):
    """A non-SQLite file at the ``chroma.sqlite3`` path is not chroma.

    Defends against partial writes / garbage content / anything that lands at
    the canonical path but isn't actually a SQLite database.
    """
    (tmp_path / "chroma.sqlite3").write_bytes(b"not a sqlite file" * 4)
    assert ChromaBackend.detect(str(tmp_path)) is False


def test_chroma_lexical_search_uses_sqlite_fts_not_full_collection_scan(tmp_path):
    db_path = tmp_path / "chroma.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE collections (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
        CREATE TABLE segments (id INTEGER PRIMARY KEY, collection INTEGER NOT NULL);
        CREATE TABLE embeddings (
            id INTEGER PRIMARY KEY,
            segment_id INTEGER NOT NULL,
            embedding_id TEXT,
            created_at TEXT
        );
        CREATE TABLE embedding_metadata (
            id INTEGER,
            key TEXT,
            string_value TEXT,
            int_value INTEGER,
            float_value REAL,
            bool_value INTEGER
        );
        CREATE VIRTUAL TABLE embedding_fulltext_search USING fts5(string_value);
        """
    )
    conn.execute("INSERT INTO collections(id, name) VALUES (1, 'mempalace_drawers')")
    conn.execute("INSERT INTO segments(id, collection) VALUES (1, 1)")
    ids = list(range(1, 14))
    for emb_id in ids:
        wing = "target" if emb_id == 13 else "old"
        doc = "needle shared lexical note"
        conn.execute(
            "INSERT INTO embeddings(id, segment_id, embedding_id, created_at) VALUES (?, 1, ?, ?)",
            (emb_id, f"public-{emb_id}", f"2026-01-01T00:00:{emb_id:02d}"),
        )
        conn.execute(
            "INSERT INTO embedding_fulltext_search(rowid, string_value) VALUES (?, ?)",
            (emb_id, doc),
        )
        conn.execute(
            "INSERT INTO embedding_metadata(id, key, string_value) VALUES (?, 'chroma:document', ?)",
            (emb_id, doc),
        )
        conn.execute(
            "INSERT INTO embedding_metadata(id, key, string_value) VALUES (?, 'wing', ?)",
            (emb_id, wing),
        )
    conn.commit()
    conn.close()

    class _NoScanCollection:
        name = "mempalace_drawers"

        def count(self):
            raise AssertionError("lexical_search should use Chroma sqlite FTS")

        def get(self, **_kwargs):
            raise AssertionError("lexical_search should use Chroma sqlite FTS")

    collection = ChromaCollection(_NoScanCollection(), palace_path=str(tmp_path))

    hits = collection.lexical_search(query="needle", n_results=1, where={"wing": "target"}).hits

    assert [hit.metadata["wing"] for hit in hits] == ["target"]
    # Hit ids must be the public embedding_id (so lexical_search -> get(ids=...)
    # round-trips), not the internal embeddings.id rowid.
    assert [hit.id for hit in hits] == ["public-13"]


def test_chroma_lexical_search_ids_roundtrip_through_get(tmp_path):
    """lexical_search must return public drawer ids that get(ids=...) accepts.

    Regression for the sqlite FTS path returning the internal rowid instead of
    embeddings.embedding_id, which silently broke hybrid search id round-trips.
    """
    backend = ChromaBackend()
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
    col.add(
        ids=["drawer-alpha", "drawer-bravo", "drawer-charlie"],
        documents=[
            "rareterm needle lexical note",
            "unrelated content here",
            "another rareterm needle entry",
        ],
        metadatas=[{"wing": "w"}, {"wing": "w"}, {"wing": "w"}],
    )
    hits = col.lexical_search(query="rareterm needle", n_results=5).hits
    hit_ids = [hit.id for hit in hits]
    assert hit_ids, "expected lexical hits"
    assert set(hit_ids) <= {"drawer-alpha", "drawer-bravo", "drawer-charlie"}
    # Every returned id must resolve back through get() — proving it is a public id.
    fetched = col.get(ids=hit_ids)
    assert set(fetched.ids) == set(hit_ids)
    backend.close()


def test_chroma_lexical_search_window_keeps_best_match_filed_last(tmp_path):
    """The capped FTS window holds the best matches, not the first ones filed.

    Regression for #2667: with more than 500 matches and no ``where``, the
    window was read in rowid order, so a strong match filed late was never
    scored.
    """
    backend = ChromaBackend()
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
    ids = [f"filler-{i:03d}" for i in range(600)] + ["target"]
    documents = [
        f"Note {i}: a kestrel was seen near the north field during the morning survey."
        for i in range(600)
    ] + ["The kestrel migration is blocked on the kestrel migration permit."]
    for start in range(0, len(ids), 200):
        batch = slice(start, start + 200)
        col.add(
            ids=ids[batch],
            documents=documents[batch],
            embeddings=[[1.0, 0.0, 0.0]] * len(ids[batch]),
            metadatas=[{"wing": "w"}] * len(ids[batch]),
        )

    hits = col.lexical_search(query="kestrel migration", n_results=5).hits

    assert [hit.id for hit in hits][:1] == ["target"]
    backend.close()


def test_query_rejects_missing_input():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)
    with pytest.raises(ValueError):
        collection.query()


def test_query_rejects_both_texts_and_embeddings():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)
    with pytest.raises(ValueError):
        collection.query(query_texts=["q"], query_embeddings=[[0.1, 0.2]])


def test_query_rejects_empty_input_list():
    fake = _FakeCollection()
    collection = ChromaCollection(fake)
    with pytest.raises(ValueError):
        collection.query(query_texts=[])


def test_query_empty_preserves_embeddings_outer_shape_when_requested():
    fake = _FakeCollection(
        query_response={"ids": [], "documents": [], "metadatas": [], "distances": []}
    )
    collection = ChromaCollection(fake)

    requested = collection.query(query_texts=["q1", "q2"], include=["documents", "embeddings"])
    assert requested.embeddings == [[], []]

    not_requested = collection.query(query_texts=["q1", "q2"], include=["documents"])
    assert not_requested.embeddings is None


def test_chroma_close_palace_releases_sqlite_lock_for_reopen(tmp_path):
    """close_palace must release chromadb's rust-side SQLite file lock so
    a fresh PersistentClient on the same path after shutil.rmtree can
    write without hitting SQLITE_READONLY_DBMOVED."""
    backend = ChromaBackend()
    palace_path = tmp_path / "palace-a"
    ref = PalaceRef(id=str(palace_path), local_path=str(palace_path))

    col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
    col.upsert(documents=["hello"], ids=["a"], metadatas=[{"k": "v"}])

    backend.close_palace(ref)
    shutil.rmtree(palace_path)

    col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
    col.upsert(documents=["world"], ids=["b"], metadatas=[{"k": "v2"}])
    assert col.count() == 1


def test_chroma_close_releases_all_cached_clients(tmp_path):
    """close() must release every cached client's SQLite file lock so any
    of their palace paths can be reopened by a fresh backend in the same
    process."""
    backend = ChromaBackend()
    palace_a = tmp_path / "palace-a"
    palace_b = tmp_path / "palace-b"
    ref_a = PalaceRef(id=str(palace_a), local_path=str(palace_a))
    ref_b = PalaceRef(id=str(palace_b), local_path=str(palace_b))

    for ref in (ref_a, ref_b):
        backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True).upsert(
            documents=["x"], ids=["x"], metadatas=[{"k": "v"}]
        )

    backend.close()

    for path in (palace_a, palace_b):
        shutil.rmtree(path)
        ref = PalaceRef(id=str(path), local_path=str(path))
        fresh = ChromaBackend()
        col = fresh.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        col.upsert(documents=["y"], ids=["y"], metadatas=[{"k": "v2"}])
        assert col.count() == 1
        fresh.close()


def test_chroma_cache_invalidates_when_db_file_missing(tmp_path):
    """A palace rebuild that removes chroma.sqlite3 must drop the stale cache.

    Primes backend._clients/_freshness directly with a sentinel rather than
    opening a real ``PersistentClient``: on Windows the sqlite file handle
    would still be live and ``Path.unlink`` would raise ``PermissionError``,
    making the test unable to exercise the branch we care about. The decision
    logic under test is pure (no chromadb calls before the branch), so a
    sentinel is sufficient.
    """
    backend = ChromaBackend()
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    db_file = palace_path / "chroma.sqlite3"
    db_file.write_bytes(b"")  # any file is enough for _db_stat to see it
    st = db_file.stat()

    sentinel = object()
    backend._clients[str(palace_path)] = sentinel
    backend._freshness[str(palace_path)] = (st.st_ino, st.st_mtime)

    # Simulate a rebuild mid-flight: chroma.sqlite3 goes away. Safe to unlink
    # because nothing in this test is holding an OS handle on the file.
    db_file.unlink()

    prior_freshness = (st.st_ino, st.st_mtime)
    new_client = backend._client(str(palace_path))
    # Cache was replaced (not the sentinel) and freshness reflects the post-
    # rebuild stat (chromadb re-creates chroma.sqlite3 during PersistentClient
    # construction; _client re-stats after the constructor so freshness is
    # not frozen at the pre-rebuild value). The stale cached sentinel would
    # have served wrong data if returned.
    assert new_client is not sentinel
    assert backend._freshness[str(palace_path)] != prior_freshness


def test_chroma_cache_picks_up_db_created_after_first_open(tmp_path):
    """The 0 → nonzero stat transition invalidates a cache built before the DB existed."""
    backend = ChromaBackend()
    palace_path = tmp_path / "palace"
    palace_path.mkdir()

    # Seed an entry in the caches as if a prior _client() call had opened the
    # palace when chroma.sqlite3 did not exist yet. Freshness (0, 0.0) is the
    # signal that the DB was absent at cache time.
    sentinel = object()
    backend._clients[str(palace_path)] = sentinel
    backend._freshness[str(palace_path)] = (0, 0.0)

    # The DB file now appears (real chromadb would have created it by now).
    # Use a real chromadb call so _fix_blob_seq_ids and PersistentClient succeed.
    import chromadb as _chromadb

    _chromadb.PersistentClient(path=str(palace_path)).get_or_create_collection("seed")
    assert (palace_path / "chroma.sqlite3").is_file()

    # Next _client() call must detect the 0 → nonzero transition and rebuild.
    refreshed = backend._client(str(palace_path))
    assert refreshed is not sentinel
    assert backend._freshness[str(palace_path)] != (0, 0.0)


def _count_persistent_clients(monkeypatch):
    """Patch ``chromadb.PersistentClient`` with a counting passthrough.

    Returns the list whose length is the number of constructions so far.
    """
    built = []
    real = chromadb.PersistentClient

    def counting(*args, **kwargs):
        built.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(chromadb, "PersistentClient", counting)
    return built


def test_chroma_client_cache_survives_its_own_writes(tmp_path, monkeypatch):
    """Opening several collections must not rebuild the client each time.

    Regression for the unbounded-memory bug: ``PersistentClient(...)`` writes
    to ``chroma.sqlite3``, so an mtime stamp taken at construction time was
    already stale by the time the *next* open checked it. A search opens
    ``mempalace_drawers`` then ``mempalace_closets``, so the first open
    invalidated the cache for the second, and every search rebuilt the client
    and reloaded both HNSW segments -- ~440 MB per collection on a large
    palace, never released, until the server sat on multiple GB.

    The invariant that matters is construction *count*: one client for a
    palace that nothing else is writing to, no matter how many opens.
    """
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    ref = PalaceRef(id=str(palace_path), local_path=str(palace_path))
    backend = ChromaBackend()
    built = _count_persistent_clients(monkeypatch)

    # A tmp palace with no drawers opens in well under the 0.01s epsilon, so
    # its own writes land inside a single mtime tick and the bug stays hidden.
    # Model the real palace instead: push the mtime forward from inside
    # get_collection (_pin_hnsw_threads is the last step before the restamp)
    # so every open leaves the DB visibly newer than the stamp that preceded
    # it -- which is exactly what a 165k-drawer palace does on its own.
    real_pin = chroma_module._pin_hnsw_threads

    def pin_and_touch(collection):
        result = real_pin(collection)
        db_file = palace_path / "chroma.sqlite3"
        if db_file.is_file():
            st = db_file.stat()
            os.utime(db_file, (st.st_atime, st.st_mtime + 1))
        return result

    monkeypatch.setattr(chroma_module, "_pin_hnsw_threads", pin_and_touch)

    try:
        for _ in range(3):
            for name in ("mempalace_drawers", "mempalace_closets"):
                backend.get_collection(palace=ref, collection_name=name, create=True)
        assert len(built) == 1, f"rebuilt the client {len(built)} times for one palace"
    finally:
        backend.close()


def test_chroma_collection_write_does_not_rebuild_client(tmp_path, monkeypatch):
    """Filing a drawer must not make the next open reload the index.

    A write through ChromaCollection moves chroma.sqlite3's mtime, which is
    the same signal _client() reads to detect an external change. Without a
    re-baseline the file-then-search cycle -- the hot path for hook-driven
    filing -- rebuilt the client on every iteration and reloaded every HNSW
    segment it had already paid for.
    """
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    ref = PalaceRef(id=str(palace_path), local_path=str(palace_path))
    backend = ChromaBackend()
    built = _count_persistent_clients(monkeypatch)

    try:
        col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        assert len(built) == 1

        for i in range(3):
            col.upsert(documents=[f"doc {i}"], ids=[f"id{i}"], metadatas=[{"k": "v"}])
            backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        assert len(built) == 1, f"a write forced {len(built) - 1} client rebuild(s)"
    finally:
        backend.close()


def test_chroma_client_cache_still_rebuilds_on_external_write(tmp_path, monkeypatch):
    """Re-stamping our own writes must not blind the cache to somebody else's.

    The memory fix works by treating the freshness stat as "the DB as this
    backend last left it". That is only safe if a genuine external change --
    a peer sync, a concurrent ``mine``, a restore -- still forces the rebuild
    that #2002/#2028 rely on to avoid serving a stale HNSW segment.
    """
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    ref = PalaceRef(id=str(palace_path), local_path=str(palace_path))
    backend = ChromaBackend()
    built = _count_persistent_clients(monkeypatch)

    try:
        backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        assert len(built) == 1

        # Somebody else writes the palace. Move the mtime well past the 0.01s
        # epsilon so the change is unambiguous on coarse-grained filesystems.
        db_file = palace_path / "chroma.sqlite3"
        st = db_file.stat()
        os.utime(db_file, (st.st_atime, st.st_mtime + 60))

        backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        assert len(built) == 2, "external write did not invalidate the cached client"
    finally:
        backend.close()


def test_chroma_restamp_ignores_uncached_palace(tmp_path):
    """``_restamp`` must not resurrect a stamp for an evicted palace.

    ``close_palace`` can race an in-flight ``get_collection``; if the restamp
    that follows re-added a freshness entry with no client behind it, the next
    open would compare against a stamp it never earned.
    """
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    (palace_path / "chroma.sqlite3").write_bytes(b"")

    backend = ChromaBackend()
    backend._restamp(str(palace_path))
    assert str(palace_path) not in backend._freshness


def test_chroma_client_rebuild_closes_displaced_client(tmp_path, monkeypatch):
    """A rebuild must close the client it replaces, not just drop the reference.

    The displaced client pins its own copy of every HNSW segment it opened;
    dict eviction alone leaves that native memory allocated for the life of
    the process.
    """
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    db_file = palace_path / "chroma.sqlite3"
    db_file.write_bytes(b"")
    st = db_file.stat()

    closed = []

    class _Sentinel:
        def close(self):
            closed.append(1)

    backend = ChromaBackend()
    backend._clients[str(palace_path)] = _Sentinel()
    backend._freshness[str(palace_path)] = (st.st_ino, st.st_mtime)
    backend._system_generation[str(palace_path)] = chroma_module.chroma_system_generation()
    # External write forces the rebuild branch.
    os.utime(db_file, (st.st_atime, st.st_mtime + 60))

    try:
        backend._client(str(palace_path))
        assert closed == [1], "displaced client was dropped without being closed"
    finally:
        backend.close()


def test_chroma_client_rebuild_stops_each_displaced_system(tmp_path, monkeypatch):
    """#2375: every external-change rebuild must stop its displaced System."""
    from chromadb.config import System

    stopped = []
    original_stop = System.stop

    def recording_stop(system, *args, **kwargs):
        stopped.append(system)
        return original_stop(system, *args, **kwargs)

    monkeypatch.setattr(System, "stop", recording_stop)

    palace_path = tmp_path / "palace"
    backend = ChromaBackend()
    displaced_systems = []

    try:
        client = backend._client(str(palace_path))
        db_file = palace_path / "chroma.sqlite3"
        assert db_file.is_file()

        for _ in range(3):
            displaced_systems.append(client._system)
            st = db_file.stat()
            os.utime(db_file, (st.st_atime, st.st_mtime + 60))
            client = backend._client(str(palace_path))

        assert stopped == displaced_systems
        assert client._system not in displaced_systems
    finally:
        backend.close()


def test_base_collection_update_default_rejects_mismatched_lengths():
    """The ABC default update() raises ValueError rather than silently misaligning."""
    from mempalace.backends.base import BaseCollection

    collection = ChromaCollection(_FakeCollection())

    with pytest.raises(ValueError, match="documents length"):
        BaseCollection.update(collection, ids=["1", "2"], documents=["only-one"])

    with pytest.raises(ValueError, match="metadatas length"):
        BaseCollection.update(collection, ids=["1", "2"], metadatas=[{"k": 9}])


class _PagedCollection:
    """Minimal collection exposing only ``get`` with real limit/offset paging."""

    def __init__(self, records):
        self._records = records
        self.calls = []

    def get(self, *, ids=None, where=None, limit=None, offset=None, include=None, **kwargs):
        self.calls.append({"where": where, "limit": limit, "offset": offset, "include": include})
        rows = self._records
        if where:
            rows = [r for r in rows if all(r[1].get(k) == v for k, v in where.items())]
        start = offset or 0
        end = start + (limit if limit is not None else len(rows))
        page = rows[start:end]
        return GetResult(
            ids=[r[0] for r in page],
            documents=[r[2] for r in page],
            metadatas=[r[1] for r in page],
        )


def _recent(collection, **kwargs):
    from mempalace.backends.base import BaseCollection

    return BaseCollection.get_recent(collection, **kwargs)


def test_base_get_recent_default_sorts_window_newest_first():
    """The ABC default scans a window and sorts it locally by filed_at."""
    col = _PagedCollection(
        [
            ("a", {"filed_at": "2024-01-01T00:00:00Z"}, "oldest"),
            ("b", {"filed_at": "2026-08-06T00:00:00Z"}, "newest"),
            ("c", {"filed_at": "2025-05-05T00:00:00Z"}, "middle"),
        ]
    )
    page = _recent(col, limit=10)
    assert page.ids == ["b", "c", "a"]
    assert page.documents == ["newest", "middle", "oldest"]


def test_base_get_recent_default_sorts_missing_field_last():
    col = _PagedCollection(
        [
            ("a", {}, "undated"),
            ("b", {"filed_at": ""}, "empty"),
            ("c", {"filed_at": 20260806}, "not-a-string"),
            ("d", {"filed_at": "2025-01-01T00:00:00Z"}, "dated"),
        ]
    )
    assert _recent(col, limit=10).ids[0] == "d"
    assert set(_recent(col, limit=10).ids[1:]) == {"a", "b", "c"}


def test_base_get_recent_default_window_is_capped_at_limit():
    """The default is approximate above ``limit``: it only sees the first window.

    This is exactly the scan-order limitation documented on #1630 — a backend
    that can push ORDER BY into storage overrides the method to fix it.
    """
    records = [("old%d" % i, {"filed_at": "2020-01-01T00:00:00Z"}, "old") for i in range(1200)]
    records.append(("newest", {"filed_at": "2026-08-06T00:00:00Z"}, "the newest drawer"))
    col = _PagedCollection(records)

    page = _recent(col, limit=1000)

    assert len(page.ids) == 1000
    assert "newest" not in page.ids
    # Paged in 500-record batches rather than one giant fetch.
    assert [c["limit"] for c in col.calls] == [500, 500]
    assert [c["offset"] for c in col.calls] == [0, 500]


def test_base_get_recent_default_passes_where_and_zero_limit():
    col = _PagedCollection(
        [
            ("a", {"wing": "x", "filed_at": "2024-01-01T00:00:00Z"}, "x drawer"),
            ("b", {"wing": "y", "filed_at": "2026-01-01T00:00:00Z"}, "y drawer"),
        ]
    )
    page = _recent(col, limit=10, where={"wing": "x"})
    assert page.ids == ["a"]
    assert col.calls[0]["where"] == {"wing": "x"}

    assert _recent(col, limit=0).ids == []


def test_base_get_recent_default_honours_include_projection():
    """Unrequested projections come back empty, as they do from ``get``.

    ``metadatas`` is fetched from the backend regardless because the local
    sort reads ``order_field`` out of it, but it is only returned when the
    caller asked for it. Without that, a backend without recency pushdown
    would answer ``include=["metadatas"]`` with a list of padding strings
    while pgvector answers with ``[]``.
    """

    class _ProjectingCollection:
        """Honours ``include`` the way the real backends do."""

        def __init__(self):
            self.calls = []

        def get(self, *, include=None, limit=None, offset=None, **kwargs):
            self.calls.append(list(include or []))
            if offset:
                return GetResult(ids=[], documents=[], metadatas=[])
            keys = set(include or [])
            return GetResult(
                ids=["a", "b"],
                documents=["older", "newer"] if "documents" in keys else [],
                metadatas=(
                    [
                        {"filed_at": "2024-01-01T00:00:00Z"},
                        {"filed_at": "2026-01-01T00:00:00Z"},
                    ]
                    if "metadatas" in keys
                    else []
                ),
            )

    col = _ProjectingCollection()
    page = _recent(col, limit=5, include=["metadatas"])
    assert page.ids == ["b", "a"]
    assert page.documents == []
    assert page.metadatas == [
        {"filed_at": "2026-01-01T00:00:00Z"},
        {"filed_at": "2024-01-01T00:00:00Z"},
    ]

    col = _ProjectingCollection()
    page = _recent(col, limit=5, include=["documents"])
    # metadatas are fetched anyway so the sort has order_field to read...
    assert "metadatas" in col.calls[0]
    # ...which is why the newest document leads, but they are not returned.
    assert page.documents == ["newer", "older"]
    assert page.metadatas == []


def test_base_get_recent_default_accepts_dict_shaped_get():
    """Collections still returning Chroma-shaped dicts page correctly."""

    class _DictCollection:
        def get(self, **kwargs):
            if kwargs.get("offset"):
                return {"ids": [], "documents": [], "metadatas": []}
            return {
                "ids": ["a", "b"],
                "documents": ["older", "newer"],
                "metadatas": [
                    {"filed_at": "2024-01-01T00:00:00Z"},
                    {"filed_at": "2026-01-01T00:00:00Z"},
                ],
            }

    assert _recent(_DictCollection(), limit=5).documents == ["newer", "older"]


def _recent_palace(tmp_path):
    """A Chroma collection whose recency order has ties, undated rows, typed
    metadata, a sparse wing, and a record with no metadata at all."""
    import random

    palace = tmp_path / "palace"
    col = ChromaBackend().get_collection(
        palace=PalaceRef(id=str(palace), local_path=str(palace)),
        collection_name="mempalace_drawers",
        create=True,
    )
    rng = random.Random(5)
    ids, docs, metas, vecs = [], [], [], []
    for i in range(200):
        meta = {
            "wing": "rare" if i % 50 == 0 else rng.choice(["a", "b"]),
            "room": rng.choice(["x", "y"]),
            "n": i,
            "f": i / 3,
            "flag": i % 3 == 0,
        }
        roll = rng.random()
        if roll < 0.7:
            meta["filed_at"] = f"2026-09-{rng.randint(1, 9):02d}T00:00:00"
        elif roll < 0.85:
            meta["filed_at"] = ""
        ids.append(f"d{i}")
        docs.append(f"doc {i}")
        metas.append(meta)
        vecs.append([rng.random() for _ in range(4)])
    col.add(ids=ids, documents=docs, metadatas=metas, embeddings=vecs)
    col.add(ids=["bare"], documents=["no metadata"], embeddings=[[0.1] * 4])
    return col


@pytest.mark.parametrize("filter_driven", [True, False], ids=["filter_driven", "order_driven"])
def test_chroma_get_recent_matches_exact_order_from_sqlite(tmp_path, monkeypatch, filter_driven):
    """The sqlite window is the true newest ``limit``: the base default's
    order over the whole matching set, cut to ``limit``, and never a Chroma
    ``get`` (which loads the whole HNSW segment first)."""
    from mempalace.backends.base import BaseCollection

    col = _recent_palace(tmp_path)
    monkeypatch.setattr(chroma_sqlite, "_RECENT_FILTER_DRIVEN_MAX", 10**9 if filter_driven else 0)
    wheres = [
        None,
        {"wing": "a"},
        {"wing": "rare"},
        {"$and": [{"room": "x"}, {"wing": {"$eq": "b"}}]},
        {"wing": "missing"},
        # A wing with its old spellings (wing_aliases).
        {"wing": {"$in": ["rare", "missing", "b"]}},
        {"$and": [{"wing": {"$in": ["a", "rare"]}}, {"room": "y"}]},
    ]
    exact = {
        repr(where): BaseCollection.get_recent(col, limit=10_000, where=where) for where in wheres
    }

    def _no_chroma_get(**_kwargs):
        raise AssertionError("Chroma get() loads the HNSW segment")

    monkeypatch.setattr(col._collection, "get", _no_chroma_get)
    for where in wheres:
        full = exact[repr(where)]
        for limit in (1, 3, 25, 120, 1000):
            got = col.get_recent(limit=limit, where=where)
            assert got.ids == full.ids[:limit], (where, limit)
            assert got.documents == full.documents[:limit], (where, limit)
            assert got.metadatas == full.metadatas[:limit], (where, limit)


def test_chroma_get_recent_falls_back_for_filters_sqlite_does_not_evaluate(tmp_path):
    from mempalace.backends.base import BaseCollection

    col = _recent_palace(tmp_path)
    where = {"n": {"$gte": 150}}
    assert chroma_sqlite._string_equalities(where) is None
    got = col.get_recent(limit=5, where=where)
    assert got.ids == BaseCollection.get_recent(col, limit=5, where=where).ids
    assert all(meta["n"] >= 150 for meta in got.metadatas)


def test_chroma_get_recent_honours_include_projection(tmp_path):
    col = _recent_palace(tmp_path)
    got = col.get_recent(limit=3, include=["documents"])
    assert len(got.ids) == 3 and len(got.documents) == 3
    assert got.metadatas == []


def test_chroma_advertises_exact_recency_order():
    assert "supports_recency_order" in ChromaBackend.capabilities


def _insert_vector_segment_ghost(palace: Path) -> None:
    """A VECTOR-segment embeddings row with drawer-shaped metadata.

    Current chromadb stores drawers on the METADATA segment only. A row on
    the VECTOR segment must not come back from the sqlite readers.
    """
    conn = sqlite3.connect(palace / "chroma.sqlite3")
    try:
        vector_id = conn.execute("SELECT id FROM segments WHERE scope = 'VECTOR'").fetchone()[0]
        cursor = conn.execute(
            "INSERT INTO embeddings (segment_id, embedding_id, seq_id) VALUES (?, 'ghost', 99)",
            (vector_id,),
        )
        row_id = cursor.lastrowid
        conn.executemany(
            "INSERT INTO embedding_metadata (id, key, string_value) VALUES (?, ?, ?)",
            [
                (row_id, "chroma:document", "ghost doc"),
                (row_id, "filed_at", "2099-01-01T00:00:00"),
                (row_id, "wing", "vector-only"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("filter_driven", [True, False], ids=["filter_driven", "order_driven"])
def test_chroma_sqlite_readers_skip_vector_segment_rows(tmp_path, monkeypatch, filter_driven):
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    backend = ChromaBackend()
    try:
        col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        col.add(
            ids=["real"],
            documents=["real doc"],
            embeddings=[[0.1, 0.2, 0.3, 0.4]],
            metadatas=[{"wing": "a", "filed_at": "2020-01-01T00:00:00"}],
        )
    finally:
        backend.close()
    _insert_vector_segment_ghost(palace)

    monkeypatch.setattr(chroma_sqlite, "_RECENT_FILTER_DRIVEN_MAX", 10**9 if filter_driven else 0)
    backend = ChromaBackend()
    try:
        col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=False)
        recent = col.get_recent(limit=10)
        assert recent.ids == ["real"]
        assert recent.documents == ["real doc"]
        scoped = col.get_recent(limit=10, where={"wing": "vector-only"})
        assert scoped.ids == []
        metas = col.get_all_metadata()
        assert len(metas) == 1
        assert metas[0]["wing"] == "a"
        assert metas[0]["filed_at"] == "2020-01-01T00:00:00"
    finally:
        backend.close()


def test_chroma_get_all_metadata_reads_sqlite_in_one_pass(tmp_path, monkeypatch):
    """Same list the base implementation pages out (order, typed values, None
    for a drawer without metadata), without Chroma's OFFSET paging."""
    from mempalace.backends.base import BaseCollection

    col = _recent_palace(tmp_path)
    expected = BaseCollection.get_all_metadata(col)

    def _no_chroma_get(**_kwargs):
        raise AssertionError("Chroma get() pages with SQL OFFSET")

    monkeypatch.setattr(col._collection, "get", _no_chroma_get)
    assert col.get_all_metadata() == expected
    assert expected[-1] is None  # the "bare" drawer


def test_chroma_iter_metadata_projects_keys_and_requires_a_key(tmp_path):
    col = _recent_palace(tmp_path)
    rows = list(col.iter_metadata(["wing", "flag"]))
    assert len(rows) == 200  # the bare drawer has neither key
    assert all(set(row) == {"wing", "flag"} for row in rows)
    assert isinstance(rows[0]["flag"], bool)
    dated = list(col.iter_metadata(["filed_at"], require_key="filed_at"))
    holding = [m for m in col.get_all_metadata() if m and isinstance(m.get("filed_at"), str)]
    assert len(dated) == len(holding) > 0  # an empty string is still a string value
    assert col.iter_metadata(["wing"], require_key="missing_key") is not None
    assert list(col.iter_metadata(["wing"], require_key="missing_key")) == []


def test_chroma_iter_metadata_equals_scopes_the_scan(tmp_path):
    col = _recent_palace(tmp_path)
    everything = [m for m in col.get_all_metadata() if m]
    rare = list(col.iter_metadata(["wing", "room"], equals={"wing": "rare"}))
    assert rare == [
        {"wing": m["wing"], "room": m["room"]} for m in everything if m["wing"] == "rare"
    ]
    assert len(rare) == 4
    # Several equalities all apply, and they combine with require_key.
    rare_x = list(col.iter_metadata(["room"], equals={"wing": "rare", "room": "x"}))
    assert rare_x == [{"room": "x"}] * sum(
        1 for m in everything if m["wing"] == "rare" and m["room"] == "x"
    )
    dated_a = list(col.iter_metadata(["wing"], require_key="filed_at", equals={"wing": "a"}))
    assert len(dated_a) == sum(
        1 for m in everything if m["wing"] == "a" and isinstance(m.get("filed_at"), str)
    )
    assert list(col.iter_metadata(["wing"], equals={"wing": "no_such_wing"})) == []


def test_chroma_backend_accepts_palace_ref_kwarg(tmp_path):
    palace_path = tmp_path / "palace"
    backend = ChromaBackend()
    collection = backend.get_collection(
        palace=PalaceRef(id=str(palace_path), local_path=str(palace_path)),
        collection_name="mempalace_drawers",
        create=True,
    )
    assert palace_path.is_dir()
    assert isinstance(collection, ChromaCollection)


def test_chroma_backend_create_false_raises_without_creating_directory(tmp_path):
    palace_path = tmp_path / "missing-palace"

    with pytest.raises(FileNotFoundError):
        ChromaBackend().get_collection(
            str(palace_path),
            collection_name="mempalace_drawers",
            create=False,
        )

    assert not palace_path.exists()


def test_chroma_backend_create_true_creates_directory_and_collection(tmp_path):
    palace_path = tmp_path / "palace"

    collection = ChromaBackend().get_collection(
        str(palace_path),
        collection_name="mempalace_drawers",
        create=True,
    )

    assert palace_path.is_dir()
    assert isinstance(collection, ChromaCollection)

    client = chromadb.PersistentClient(path=str(palace_path))
    client.get_collection("mempalace_drawers")


def test_palace_wrapper_embeds_for_chroma(tmp_path, monkeypatch):
    """Normal Chroma callers should not rely on Chroma's internal ONNX embedder."""
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.backends.embedding_wrapper import EmbeddingCollection
    from mempalace.palace import get_collection

    calls = []

    def fake_embed(texts, **_kwargs):
        texts = list(texts)
        calls.append(texts)
        return [[float(len(text)), 1.0, 0.0, 0.0] for text in texts]

    monkeypatch.setattr(embedding_wrapper, "_embed_texts", fake_embed)

    col = get_collection(str(tmp_path), create=True, backend="chroma")
    assert isinstance(col, EmbeddingCollection)

    col.add(ids=["a"], documents=["alpha"], metadatas=[{"wing": "w"}])
    result = col.query(query_texts=["alpha"], n_results=1)

    assert result.ids == [["a"]]
    assert calls == [["alpha"], ["alpha"]]


def test_chroma_backend_creates_collection_with_cosine_distance(tmp_path):
    palace_path = tmp_path / "palace"

    ChromaBackend().get_collection(
        str(palace_path),
        collection_name="mempalace_drawers",
        create=True,
    )

    client = chromadb.PersistentClient(path=str(palace_path))
    col = client.get_collection("mempalace_drawers")
    assert col.metadata.get("hnsw:space") == "cosine"


def test_chroma_backend_sets_hnsw_write_defaults_on_creation(tmp_path):
    """HNSW batch/sync thresholds must land on freshly-created collection metadata.

    That both keys land covers #1161, where the configuration was silently dropped.
    The values are chromadb's own documented defaults, so a collection this backend
    creates indexes on the same terms as one chromadb creates itself.
    """
    palace_path = tmp_path / "palace"

    ChromaBackend().get_collection(
        str(palace_path),
        collection_name="mempalace_drawers",
        create=True,
    )

    client = chromadb.PersistentClient(path=str(palace_path))
    col = client.get_collection("mempalace_drawers")
    batch = col.metadata.get("hnsw:batch_size")
    sync = col.metadata.get("hnsw:sync_threshold")
    assert batch == 100
    assert sync == 1000
    assert batch <= sync, "chromadb permits batch_size <= sync_threshold"


def test_chroma_backend_create_collection_sets_hnsw_write_defaults(tmp_path):
    """The same defaults must apply via the legacy create_collection() path."""
    palace_path = tmp_path / "palace"

    ChromaBackend().create_collection(str(palace_path), "mempalace_drawers")

    client = chromadb.PersistentClient(path=str(palace_path))
    col = client.get_collection("mempalace_drawers")
    assert col.metadata.get("hnsw:batch_size") == 100
    assert col.metadata.get("hnsw:sync_threshold") == 1000


def test_sub_threshold_mine_survives_reopen_and_escapes_quarantine(tmp_path):
    """Regression for #1579, asserted as the PROPERTY, not the mechanism.

    #1579 is a durability bug: a sub-threshold mine lost its drawers when
    quarantine_stale_hnsw renamed the segment away on cold open. So assert what
    the user needs — the drawers read back from a FRESH backend, and quarantine
    leaves the segment alone.

    Asserting the mechanism instead (index_metadata.pickle present after 3
    records) only holds at sync_threshold=2, a value chromadb's own parameter
    validation rejects. Under chromadb's documented thresholds the Rust writer
    keeps the tail durable WITHOUT a pickle, so
    the pickle is rightly absent here and asserting on it would fail a healthy
    palace.
    """
    palace_path = str(tmp_path / "palace")
    backend = ChromaBackend()
    try:
        col = backend.get_collection(palace_path, "mempalace_drawers", create=True)
        col.upsert(
            ids=["a", "b", "c"],
            documents=["doc a", "doc b", "doc c"],
            embeddings=[[0.1] * _TEST_EMBED_DIM, [0.2] * _TEST_EMBED_DIM, [0.3] * _TEST_EMBED_DIM],
            metadatas=[{"wing": "t"}, {"wing": "t"}, {"wing": "t"}],
        )
    finally:
        backend.close()

    # Quarantine runs on cold open; stale_seconds=0.0 forces the integrity gate
    # onto every segment regardless of mtime delta, so the gate itself is proven.
    moved = quarantine_stale_hnsw(palace_path, stale_seconds=0.0)
    assert moved == [], f"quarantine fired on a healthy sub-threshold segment: {moved}"

    for entry in (tmp_path / "palace").iterdir():
        if entry.is_dir() and not entry.name.startswith("."):
            assert _segment_appears_healthy(str(entry))

    # The durability claim: a FRESH backend still finds every drawer, and the
    # vector index still answers.
    reopened = ChromaBackend()
    try:
        col = reopened.get_collection(palace_path, "mempalace_drawers")
        assert col.count() == 3, "sub-threshold mine lost drawers across reopen"
        hits = col.query(query_embeddings=[[0.1] * _TEST_EMBED_DIM], n_results=3)
        assert len(hits["ids"][0]) == 3, "vector index empty after reopen"
    finally:
        reopened.close()


def test_single_record_upsert_not_quarantined(tmp_path):
    """A single-record upsert must not trigger quarantine.

    A one-record segment sits below the HNSW thresholds, so chromadb never
    persists: no index_metadata.pickle, no link_lists.bin data.
    _segment_appears_healthy must read that combination as sub-threshold
    (never persisted), not as corruption.
    """
    palace_path = str(tmp_path / "palace")
    backend = ChromaBackend()
    try:
        col = backend.get_collection(palace_path, "mempalace_drawers", create=True)
        col.upsert(
            ids=["solo"],
            documents=["only one drawer"],
            embeddings=[[0.5] * _TEST_EMBED_DIM],
            metadatas=[{"wing": "t"}],
        )
    finally:
        backend.close()

    for entry in (tmp_path / "palace").iterdir():
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        data = entry / "data_level0.bin"
        if data.exists() and data.stat().st_size > 0:
            assert _segment_appears_healthy(str(entry)), (
                f"single-record segment flagged unhealthy: data={data.stat().st_size}B"
            )

    moved = quarantine_stale_hnsw(palace_path, stale_seconds=0.0)
    assert moved == [], f"quarantine fired on single-record segment: {moved}"


def test_get_collection_create_true_is_idempotent(tmp_path):
    """Calling get_collection(create=True) twice on the same name must not crash.

    ChromaDB 1.5.x's Rust bindings SIGSEGV when get_or_create_collection is
    called with metadata that differs from the stored collection metadata. The
    fix splits the call into get_collection -> fallback create_collection so the
    metadata-comparison codepath in chromadb_rust_bindings is never reached for
    existing collections. Regression guard for issue #1089.
    """
    palace = str(tmp_path / "palace")
    backend = ChromaBackend()
    backend.get_collection(palace, collection_name="mempalace_drawers", create=True)
    col2 = backend.get_collection(palace, collection_name="mempalace_drawers", create=True)
    assert isinstance(col2, ChromaCollection)


def test_get_collection_create_true_preserves_existing_metadata(tmp_path):
    """Existing collection metadata is not overwritten when reopened with create=True."""
    palace = str(tmp_path / "palace")
    backend = ChromaBackend()
    backend.get_collection(palace, collection_name="mempalace_drawers", create=True)
    col = backend.get_collection(palace, collection_name="mempalace_drawers", create=True)
    assert col._collection.metadata["hnsw:space"] == "cosine"
    assert col._collection.metadata.get("hnsw:batch_size") == 100


def test_fix_blob_seq_ids_converts_blobs_to_integers(tmp_path):
    """Simulate a ChromaDB 0.6.x database with BLOB seq_ids and verify repair."""
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id)")
        # Insert BLOB seq_id like ChromaDB 0.6.x would
        blob_42 = (42).to_bytes(8, byteorder="big")
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (?)", (blob_42,))
        conn.commit()

    _fix_blob_seq_ids(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT seq_id, typeof(seq_id) FROM embeddings").fetchone()
        assert row == (42, "integer")


def test_fix_blob_seq_ids_noop_without_blobs(tmp_path):
    """No error when seq_ids are already integers."""
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id INTEGER)")
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (42)")
        conn.commit()

    _fix_blob_seq_ids(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT seq_id, typeof(seq_id) FROM embeddings").fetchone()
        assert row == (42, "integer")


def test_fix_blob_seq_ids_noop_without_database(tmp_path):
    """No error when palace has no chroma.sqlite3."""
    _fix_blob_seq_ids(str(tmp_path))  # should not raise


def test_fix_blob_seq_ids_does_not_touch_max_seq_id(tmp_path):
    """chromadb 1.5.x owns max_seq_id; the shim must not interpret its BLOBs.

    Regression guard for the 2026-04-20 incident: the old shim ran
    int.from_bytes(..., 'big') over chromadb 1.5.x's native
    b'\\x11\\x11' + ASCII-digit BLOB, producing a ~1.23e18 integer that
    silently suppressed every subsequent embeddings_queue write.
    """
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id)")
        conn.execute("CREATE TABLE max_seq_id (rowid INTEGER PRIMARY KEY, seq_id)")
        sysdb10_blob = b"\x11\x11502607"
        conn.execute("INSERT INTO max_seq_id (seq_id) VALUES (?)", (sysdb10_blob,))
        conn.commit()

    _fix_blob_seq_ids(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT seq_id, typeof(seq_id) FROM max_seq_id").fetchone()
        assert row == (sysdb10_blob, "blob")


def test_fix_blob_seq_ids_skips_sysdb10_prefix_in_embeddings(tmp_path):
    """Defense-in-depth: sysdb-10 prefix in embeddings.seq_id is skipped."""
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id)")
        sysdb10_blob = b"\x11\x11502607"
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (?)", (sysdb10_blob,))
        conn.commit()

    _fix_blob_seq_ids(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT seq_id, typeof(seq_id) FROM embeddings").fetchone()
        # Still a BLOB — not converted to 1.23e18.
        assert row == (sysdb10_blob, "blob")


def test_fix_blob_seq_ids_still_converts_legacy_blobs_in_embeddings(tmp_path):
    """Regression guard: pure big-endian u64 BLOBs still convert for genuine 0.6.x."""
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id)")
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (?)", ((42).to_bytes(8, "big"),))
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (?)", (b"\x11\x11502607",))
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (?)", ((7).to_bytes(8, "big"),))
        conn.commit()

    _fix_blob_seq_ids(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        rows = conn.execute(
            "SELECT seq_id, typeof(seq_id) FROM embeddings ORDER BY rowid"
        ).fetchall()
        assert rows[0] == (42, "integer")
        assert rows[1] == (b"\x11\x11502607", "blob")  # sysdb-10 row left alone
        assert rows[2] == (7, "integer")


def test_fix_blob_seq_ids_writes_marker_after_blob_path(tmp_path):
    """The .blob_seq_ids_migrated marker is written after a successful BLOB → INTEGER conversion."""
    from mempalace.backends.chroma import _BLOB_FIX_MARKER

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id)")
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (?)", ((42).to_bytes(8, "big"),))
        conn.commit()

    marker = tmp_path / _BLOB_FIX_MARKER
    assert not marker.exists()

    _fix_blob_seq_ids(str(tmp_path))

    assert marker.is_file(), "marker must be written after a successful migration"


def test_fix_blob_seq_ids_writes_marker_when_already_integer(tmp_path):
    """The marker is written even when the migration is a no-op (already INTEGER).

    The point of the marker is to skip the sqlite3 open on subsequent calls,
    not to record that a conversion happened. So a clean palace gets the
    marker on first run too — next ``_fix_blob_seq_ids`` call short-circuits
    before touching the sqlite3 file.
    """
    from mempalace.backends.chroma import _BLOB_FIX_MARKER

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id INTEGER)")
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (42)")
        conn.commit()

    marker = tmp_path / _BLOB_FIX_MARKER
    assert not marker.exists()

    _fix_blob_seq_ids(str(tmp_path))

    assert marker.is_file(), "marker must be written even when no BLOBs found"


def test_fix_blob_seq_ids_closes_sqlite_connection(tmp_path, monkeypatch):
    """The migration closes sqlite connections after the pre-open probe."""
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE embeddings (rowid INTEGER PRIMARY KEY, seq_id INTEGER)")
        conn.execute("INSERT INTO embeddings (seq_id) VALUES (42)")
        conn.commit()

    closed = []
    real_connect = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        def close(self):
            closed.append(True)
            super().close()

    def tracking_connect(*args, **kwargs):
        kwargs["factory"] = TrackingConnection
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("mempalace.backends.chroma.sqlite3.connect", tracking_connect)

    _fix_blob_seq_ids(str(tmp_path))

    assert closed == [True]


def test_fix_blob_seq_ids_skips_sqlite_when_marker_present(tmp_path):
    """When the marker exists, ``_fix_blob_seq_ids`` does not open sqlite3.

    This is the load-bearing property of the marker — opening Python's
    sqlite3 against a live ChromaDB 1.5.x WAL DB corrupts the next
    PersistentClient call (#1090). Once a palace has been migrated, we
    never want to open it again, even read-only.
    """
    from unittest.mock import patch

    from mempalace.backends.chroma import _BLOB_FIX_MARKER

    # Pre-create the marker so the function should short-circuit.
    db_path = tmp_path / "chroma.sqlite3"
    db_path.write_bytes(b"sentinel")  # presence required for the function to proceed
    (tmp_path / _BLOB_FIX_MARKER).touch()

    with patch("mempalace.backends.chroma.sqlite3.connect") as mock_connect:
        _fix_blob_seq_ids(str(tmp_path))

    mock_connect.assert_not_called()


# ── _fix_missing_collection_type ─────────────────────────────────────────


def test_fix_collection_type_adds_type(tmp_path):
    """Legacy config_json_str '{}' gets _type added."""
    import json

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute(
            "INSERT INTO collections (id, config_json_str) VALUES (?, ?)",
            ("col-1", "{}"),
        )
        conn.commit()

    _fix_missing_collection_type(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT config_json_str FROM collections WHERE id = 'col-1'").fetchone()
        config = json.loads(row[0])
        assert config["_type"] == "CollectionConfigurationInternal"


def test_fix_collection_type_preserves_existing(tmp_path):
    """Config that already has _type is left unchanged."""
    import json

    original = json.dumps({"_type": "CollectionConfigurationInternal", "extra": 1})
    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute(
            "INSERT INTO collections (id, config_json_str) VALUES (?, ?)",
            ("col-1", original),
        )
        conn.commit()

    _fix_missing_collection_type(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT config_json_str FROM collections WHERE id = 'col-1'").fetchone()
        assert row[0] == original


def test_fix_collection_type_noop_without_db(tmp_path):
    """No error when palace has no chroma.sqlite3, no marker written."""
    from mempalace.backends.chroma import _COLLECTION_TYPE_MARKER

    _fix_missing_collection_type(str(tmp_path))
    assert not (tmp_path / _COLLECTION_TYPE_MARKER).exists()


def test_fix_collection_type_writes_marker(tmp_path):
    """Marker is written after a successful migration."""
    from mempalace.backends.chroma import _COLLECTION_TYPE_MARKER

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute(
            "INSERT INTO collections (id, config_json_str) VALUES (?, ?)",
            ("col-1", "{}"),
        )
        conn.commit()

    marker = tmp_path / _COLLECTION_TYPE_MARKER
    assert not marker.exists()

    _fix_missing_collection_type(str(tmp_path))

    assert marker.is_file()


def test_fix_collection_type_skips_with_marker(tmp_path):
    """When the marker exists, sqlite3 is not opened."""
    from unittest.mock import patch

    from mempalace.backends.chroma import _COLLECTION_TYPE_MARKER

    db_path = tmp_path / "chroma.sqlite3"
    db_path.write_bytes(b"sentinel")
    (tmp_path / _COLLECTION_TYPE_MARKER).touch()

    with patch("mempalace.backends.chroma.sqlite3.connect") as mock_connect:
        _fix_missing_collection_type(str(tmp_path))

    mock_connect.assert_not_called()


def test_fix_collection_type_writes_marker_when_already_has_type(tmp_path):
    """Marker written even when all collections already have _type (noop case)."""
    import json

    from mempalace.backends.chroma import _COLLECTION_TYPE_MARKER

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute(
            "INSERT INTO collections (id, config_json_str) VALUES (?, ?)",
            ("col-1", json.dumps({"_type": "CollectionConfigurationInternal"})),
        )
        conn.commit()

    marker = tmp_path / _COLLECTION_TYPE_MARKER
    assert not marker.exists()

    _fix_missing_collection_type(str(tmp_path))

    assert marker.is_file(), "marker must be written even when no collections needed fixing"


def test_fix_collection_type_multi_collection_mixed(tmp_path):
    """Multiple collections: NULL, empty, and already-valid configs."""
    import json

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-null", None))
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-empty", "{}"))
        conn.execute(
            "INSERT INTO collections VALUES (?, ?)",
            ("col-ok", json.dumps({"_type": "CollectionConfigurationInternal"})),
        )
        conn.commit()

    _fix_missing_collection_type(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        rows = {
            r[0]: json.loads(r[1]) if r[1] else None
            for r in conn.execute("SELECT id, config_json_str FROM collections")
        }
    assert rows["col-null"]["_type"] == "CollectionConfigurationInternal"
    assert rows["col-empty"]["_type"] == "CollectionConfigurationInternal"
    assert rows["col-ok"] == {"_type": "CollectionConfigurationInternal"}


def test_fix_collection_type_skips_non_dict_json(tmp_path):
    """Non-dict JSON (array, null literal) is skipped without error."""
    import json

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-arr", "[]"))
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-null", "null"))
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-ok", "{}"))
        conn.commit()

    _fix_missing_collection_type(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        rows = dict(conn.execute("SELECT id, config_json_str FROM collections").fetchall())
    assert rows["col-arr"] == "[]"
    assert rows["col-null"] == "null"
    assert json.loads(rows["col-ok"])["_type"] == "CollectionConfigurationInternal"


def test_fix_collection_type_skips_malformed_json(tmp_path):
    """Malformed JSON in one row does not prevent fixing other rows."""
    import json

    db_path = tmp_path / "chroma.sqlite3"
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE collections (id TEXT PRIMARY KEY, config_json_str TEXT)")
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-bad", "{corrupt"))
        conn.execute("INSERT INTO collections VALUES (?, ?)", ("col-ok", "{}"))
        conn.commit()

    _fix_missing_collection_type(str(tmp_path))

    with closing(sqlite3.connect(str(db_path))) as conn:
        rows = dict(conn.execute("SELECT id, config_json_str FROM collections").fetchall())
    assert rows["col-bad"] == "{corrupt"
    assert json.loads(rows["col-ok"])["_type"] == "CollectionConfigurationInternal"


# ── quarantine_stale_hnsw ─────────────────────────────────────────────────


# Marker bytes for the chromadb segment metadata file. A complete
# write begins with PROTO opcode (0x80) and ends with STOP opcode
# (0x2e); _segment_appears_healthy sniffs these bytes without parsing
# the file.
_HEALTHY_META = b"\x80\x04" + b"\x00" * 32 + b"\x2e"
_CORRUPT_META = b"\x00" * 64


def _make_palace_with_segment(tmp_path, hnsw_mtime, sqlite_mtime, meta_bytes=_HEALTHY_META):
    """Helper: build a palace dir with one HNSW segment + sqlite at given
    mtimes. ``meta_bytes`` controls whether the segment looks healthy
    (default), corrupt (``_CORRUPT_META``), or has no metadata file at
    all (``None``)."""
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("")
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    (seg / "data_level0.bin").write_text("")
    if meta_bytes is not None:
        (seg / "index_metadata.pickle").write_bytes(meta_bytes)
    os.utime(seg / "data_level0.bin", (hnsw_mtime, hnsw_mtime))
    os.utime(palace / "chroma.sqlite3", (sqlite_mtime, sqlite_mtime))
    return palace, seg


def test_quarantine_stale_hnsw_renames_corrupt_segment(tmp_path):
    """Segment with stale mtime AND a malformed metadata file gets renamed."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=_CORRUPT_META,
    )
    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)
    assert len(moved) == 1
    assert ".drift-" in moved[0]
    assert not seg.exists()
    renamed = list(palace.iterdir())
    drift_dirs = [p for p in renamed if ".drift-" in p.name]
    assert len(drift_dirs) == 1
    assert (drift_dirs[0] / "data_level0.bin").exists()


def test_quarantine_stale_hnsw_leaves_healthy_segment_with_drift_alone(tmp_path):
    """Segment with stale mtime but a complete metadata file is NOT
    renamed — this is the chromadb-1.5.x async-flush steady state, not
    corruption. Production case at 06:24 PDT 2026-04-26: cold-start
    quarantine renamed three healthy segments after a clean shutdown,
    leaving 151K-drawer palace with vector_ranked=0."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=_HEALTHY_META,
    )
    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)
    assert moved == []
    assert seg.exists()


def test_quarantine_stale_hnsw_orphan_dir_falls_back_to_sqlite_mtime(tmp_path, caplog):
    """A HNSW dir with no segments row (orphaned, production case 9a0d0fab)
    resolves no collection, so the two-hop baseline is NULL — the scan must
    fall back to the shared sqlite mtime exactly as before the baseline
    existed, never treat NULL as 'fresh forever'."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=_HEALTHY_META,
    )
    con = sqlite3.connect(palace / "chroma.sqlite3")
    try:
        con.execute("CREATE TABLE segments (id TEXT, type TEXT, scope TEXT, collection TEXT)")
        con.execute(
            "CREATE TABLE embeddings (id TEXT, segment_id TEXT, embedding_id TEXT,"
            " seq_id INTEGER, created_at TEXT)"
        )
        # A different collection's segments; nothing references seg.name.
        con.execute(
            "INSERT INTO segments VALUES ('vec-other', 'urn:chroma:segment/vector/hnsw-local-persisted',"
            " 'VECTOR', 'coll-other')"
        )
        con.execute(
            "INSERT INTO segments VALUES ('meta-other', 'urn:chroma:segment/metadata/local-persisted',"
            " 'METADATA', 'coll-other')"
        )
        con.execute(
            "INSERT INTO embeddings VALUES ('e1', 'meta-other', 'emb-1', 1, ?)",
            (datetime.datetime.fromtimestamp(now - 60, tz=datetime.timezone.utc).isoformat(),),
        )
        con.commit()
    finally:
        con.close()

    with caplog.at_level(logging.INFO, logger="mempalace.backends.chroma"):
        moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert moved == []  # healthy metadata -> left in place
    assert any("mtime gap" in r.message for r in caplog.records), (
        "orphan dir did not fall back to the shared sqlite mtime baseline"
    )


def _add_segment_write_history(palace, seg_name, created_at):
    """Give the fixture palace a segments+embeddings schema with one write.

    Models chroma's real keying (verified against a production chroma.sqlite3,
    2026-11-02): embeddings rows belong to the collection's METADATA segment;
    the HNSW dir name is the VECTOR segment's id and never appears in
    embeddings.segment_id.
    """
    con = sqlite3.connect(palace / "chroma.sqlite3")
    try:
        con.execute("CREATE TABLE segments (id TEXT, type TEXT, scope TEXT, collection TEXT)")
        con.execute(
            "CREATE TABLE embeddings (id TEXT, segment_id TEXT, embedding_id TEXT,"
            " seq_id INTEGER, created_at TEXT)"
        )
        con.execute(
            "INSERT INTO segments VALUES (?, 'urn:chroma:segment/vector/hnsw-local-persisted',"
            " 'VECTOR', 'coll-1')",
            (seg_name,),
        )
        con.execute(
            "INSERT INTO segments VALUES ('meta-1', 'urn:chroma:segment/metadata/local-persisted',"
            " 'METADATA', 'coll-1')"
        )
        con.execute(
            "INSERT INTO embeddings VALUES ('e1', 'meta-1', 'emb-1', 1, ?)",
            (created_at,),
        )
        con.commit()
    finally:
        con.close()


def _add_other_collection_fresh_write(palace, created_at):
    """A second collection whose METADATA segment was written just now.

    Guards the collection scoping: coll-2's freshness must not bleed into
    coll-1's baseline (an unscoped MAX over all METADATA segments is the
    production bug in modified form — every idle wing looks fresh whenever
    any wing is written).
    """
    con = sqlite3.connect(palace / "chroma.sqlite3")
    try:
        con.execute(
            "INSERT INTO segments VALUES ('vec-2', 'urn:chroma:segment/vector/hnsw-local-persisted',"
            " 'VECTOR', 'coll-2')"
        )
        con.execute(
            "INSERT INTO segments VALUES ('meta-2', 'urn:chroma:segment/metadata/local-persisted',"
            " 'METADATA', 'coll-2')"
        )
        con.execute(
            "INSERT INTO embeddings VALUES ('e2', 'meta-2', 'emb-2', 1, ?)",
            (created_at,),
        )
        con.commit()
    finally:
        con.close()


def test_quarantine_stale_hnsw_skips_idle_segment_fresh_against_own_writes(tmp_path, caplog):
    """A long-idle collection must not trip the staleness scan forever.

    The shared chroma.sqlite3 mtime moves with EVERY collection's writes, so
    a wing that has not been written in months looks perpetually stale
    against it even though its segment is exactly as fresh as its own last
    write allows. Baseline the comparison against the segment's own newest
    embeddings row instead (production case: three wings tripping the
    flush-lag log on every server start with 20-89 day gaps).
    """
    now = 1_700_000_000.0
    idle_write = datetime.datetime.fromtimestamp(now - 90 * 86400, tz=datetime.timezone.utc)
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 90 * 86400,
        sqlite_mtime=now,
        meta_bytes=_HEALTHY_META,
    )
    # Naive 19-char UTC — the exact shape every production created_at row
    # carries (CURRENT_TIMESTAMP default), exercising the naive→UTC branch.
    _add_segment_write_history(palace, seg.name, idle_write.strftime("%Y-%m-%d %H:%M:%S"))
    _add_other_collection_fresh_write(
        palace, datetime.datetime.fromtimestamp(now - 60, tz=datetime.timezone.utc).isoformat()
    )

    with caplog.at_level(logging.INFO, logger="mempalace.backends.chroma"):
        moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert moved == []
    assert seg.exists()
    assert not any("mtime gap" in r.message for r in caplog.records), (
        "idle segment tripped the flush-lag scan despite no writes since flush"
    )


def test_quarantine_stale_hnsw_still_trips_segment_lagging_its_own_writes(tmp_path, caplog):
    """A segment older than its own last write still trips the scan.

    Writes that sit in chroma's embeddings_queue below the sync threshold
    are exactly the at-risk case (#1963): the segment file predates data
    the collection has accepted, so the mtime-gap check must keep firing
    even though the shared sqlite mtime is irrelevant here.
    """
    now = 1_700_000_000.0
    recent_write = datetime.datetime.fromtimestamp(now - 60, tz=datetime.timezone.utc)
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=_HEALTHY_META,
    )
    _add_segment_write_history(palace, seg.name, recent_write.isoformat())

    with caplog.at_level(logging.INFO, logger="mempalace.backends.chroma"):
        moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert moved == []  # healthy metadata -> left in place
    assert any("mtime gap" in r.message for r in caplog.records), (
        "segment lagging its own writes did not trip the flush-lag scan"
    )


def test_quarantine_stale_hnsw_catches_torn_pickle_after_unobserved_mutation(tmp_path):
    """A delete/update does not advance MAX(created_at), so the flush that
    applies it leaves the HNSW files NEWER than the own-write baseline. A
    pickle torn during that flush must still reach the integrity gate and be
    quarantined — the early-continue must not suppress the gate on a baseline
    that cannot observe the mutation (review P2 on #2891)."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 60,
        sqlite_mtime=now,
        meta_bytes=_CORRUPT_META,
    )
    _add_segment_write_history(
        palace,
        seg.name,
        datetime.datetime.fromtimestamp(now - 7200, tz=datetime.timezone.utc).isoformat(),
    )

    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert len(moved) == 1
    assert ".drift-" in moved[0]
    assert not seg.exists()


def test_unvouched_flush_sniff_runs_once_per_flush_version(tmp_path, caplog):
    """The unvouched-flush sniff is bounded: a healthy segment is sniffed
    once per flush version, not on every re-armed scan — otherwise every
    flushed-idle wing would log on every open, the #2887 spam this PR
    removes."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 60,
        sqlite_mtime=now,
        meta_bytes=_HEALTHY_META,
    )
    _add_segment_write_history(
        palace,
        seg.name,
        datetime.datetime.fromtimestamp(now - 7200, tz=datetime.timezone.utc).isoformat(),
    )

    with caplog.at_level(logging.DEBUG, logger="mempalace.backends.chroma"):
        first = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)
        second = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert first == [] and second == []
    assert seg.exists()
    sniffed = [r for r in caplog.records if "newer than the segment's last" in r.message]
    assert len(sniffed) == 1, "unvouched-flush sniff did not bound to one per flush version"


def test_unvouched_flush_does_not_widen_pickle_absent_exposure(tmp_path):
    """Pickle-absent segments keep the pre-fix behavior even with an
    unvouched flush: the sniff reads them as interrupted persists (#1274)
    while chromadb >= 1.5 Rust backends legitimately write no pickle
    (#2333/#2571) — routing them into the gate here would quarantine
    healthy segments."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 60,
        sqlite_mtime=now,
        meta_bytes=None,
    )
    (seg / "link_lists.bin").write_bytes(b"\x01" * 128)
    _add_segment_write_history(
        palace,
        seg.name,
        datetime.datetime.fromtimestamp(now - 7200, tz=datetime.timezone.utc).isoformat(),
    )

    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert moved == []
    assert seg.exists()


def test_quarantine_stale_hnsw_leaves_empty_segment_without_metadata_alone(tmp_path):
    """Missing metadata is okay only when the segment has no meaningful data yet."""

    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=None,
    )

    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert moved == []
    assert seg.exists()


def test_segment_without_metadata_but_with_nontrivial_data_is_unhealthy(tmp_path):
    """Interrupted persist: link_lists written but metadata absent is unhealthy."""

    seg = tmp_path / "abcd-1234-5678"
    seg.mkdir()
    (seg / "data_level0.bin").write_bytes(b"\0" * (_HNSW_MISSING_METADATA_DATA_FLOOR + 1))
    (seg / "link_lists.bin").write_bytes(b"\x01" * 128)

    assert not _segment_appears_healthy(str(seg))


def test_segment_without_metadata_and_tiny_data_is_still_treated_as_fresh(tmp_path):
    """No metadata and no link_lists means no persist was attempted; treat as fresh."""

    seg = tmp_path / "abcd-1234-5678"
    seg.mkdir()
    (seg / "data_level0.bin").write_bytes(b"\0" * _HNSW_MISSING_METADATA_DATA_FLOOR)

    assert _segment_appears_healthy(str(seg))


def test_quarantine_stale_hnsw_renames_missing_metadata_with_nontrivial_data(tmp_path):
    """Regression for #1274: missing pickle + link data must quarantine."""

    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=None,
    )
    (seg / "data_level0.bin").write_bytes(b"\0" * (_HNSW_MISSING_METADATA_DATA_FLOOR + 1))
    (seg / "link_lists.bin").write_bytes(b"\x01" * 128)
    os.utime(seg / "data_level0.bin", (now - 7200, now - 7200))

    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)

    assert len(moved) == 1
    assert ".drift-" in moved[0]
    assert not seg.exists()

    drift_dirs = [p for p in palace.iterdir() if ".drift-" in p.name]
    assert len(drift_dirs) == 1
    assert (drift_dirs[0] / "data_level0.bin").exists()


def test_quarantine_stale_hnsw_renames_truncated_metadata(tmp_path):
    """Segment with a truncated (under-floor-size) metadata file is
    quarantined — shape of a partial-flush during process kill."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=b"\x80\x04",
    )
    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)
    assert len(moved) == 1
    assert ".drift-" in moved[0]


def test_quarantine_stale_hnsw_leaves_fresh_segment_alone(tmp_path):
    """Segment with recent mtime vs sqlite is not touched (mtime gate
    short-circuits before integrity gate)."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(tmp_path, hnsw_mtime=now - 10, sqlite_mtime=now)
    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)
    assert moved == []
    assert seg.exists()


def test_quarantine_stale_hnsw_no_palace(tmp_path):
    """Missing palace path or chroma.sqlite3: return [] without raising."""
    assert quarantine_stale_hnsw(str(tmp_path / "missing")) == []
    empty = tmp_path / "empty"
    empty.mkdir()
    assert quarantine_stale_hnsw(str(empty)) == []


def test_quarantine_stale_hnsw_skips_already_quarantined(tmp_path):
    """Directories already named with ``.drift-`` suffix are never re-renamed."""
    now = 1_700_000_000.0
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("")
    os.utime(palace / "chroma.sqlite3", (now, now))
    drift = palace / "abcd-1234.drift-20260101-000000"
    drift.mkdir()
    (drift / "data_level0.bin").write_text("")
    os.utime(drift / "data_level0.bin", (now - 99999, now - 99999))

    moved = quarantine_stale_hnsw(str(palace), stale_seconds=3600.0)
    assert moved == []
    assert drift.exists()


# ── make_client cold-start gate ──────────────────────────────────────────


def test_make_client_quarantines_only_on_first_call_per_palace(tmp_path, monkeypatch):
    """Quarantine fires on first ``make_client()`` for a palace, then is
    skipped on subsequent calls — prevents runtime thrash where a daemon's
    own steady writes bump ``chroma.sqlite3`` faster than HNSW flushes,
    making the mtime heuristic falsely trigger every reconnect.

    Invalid metadata quarantine shares the same cold-start gate here; the
    more aggressive refresh path lives in ``_client()``."""
    from mempalace.backends.chroma import ChromaBackend

    palace_path = str(tmp_path / "palace")
    os.makedirs(palace_path, exist_ok=True)
    (Path(palace_path) / "chroma.sqlite3").write_text("")

    # Reset the per-process cache so this test is independent of others.
    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    calls: list[str] = []

    def _spy(path, stale_seconds=300.0):
        calls.append(path)
        return []

    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _spy)

    ChromaBackend.make_client(palace_path)
    ChromaBackend.make_client(palace_path)
    ChromaBackend.make_client(palace_path)

    assert calls == [palace_path], (
        "quarantine_stale_hnsw should fire once per palace per process, not on every reconnect"
    )


def test_make_client_gates_invalid_metadata_on_first_call(tmp_path, monkeypatch):
    """Invalid metadata quarantine is gated on the first make_client() call."""
    from mempalace.backends.chroma import ChromaBackend

    palace_path = str(tmp_path / "palace")
    os.makedirs(palace_path, exist_ok=True)
    (Path(palace_path) / "chroma.sqlite3").write_text("")

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    calls: list[str] = []

    def _invalid(path, *args, **kwargs):
        calls.append(path)
        return []

    def _stale(path, stale_seconds=300.0):
        return []

    monkeypatch.setattr("mempalace.backends.chroma.quarantine_invalid_hnsw_metadata", _invalid)
    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _stale)

    ChromaBackend.make_client(palace_path)
    ChromaBackend.make_client(palace_path)

    assert calls == [palace_path]


def test_make_client_quarantines_each_palace_independently(tmp_path, monkeypatch):
    """Two distinct palaces each get one quarantine attempt — the gate is
    keyed by palace path, not global."""
    from mempalace.backends.chroma import ChromaBackend

    palace_a = str(tmp_path / "palace_a")
    palace_b = str(tmp_path / "palace_b")
    for p in (palace_a, palace_b):
        os.makedirs(p, exist_ok=True)
        (Path(p) / "chroma.sqlite3").write_text("")

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    calls: list[str] = []

    def _spy(path, stale_seconds=300.0):
        calls.append(path)
        return []

    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _spy)

    ChromaBackend.make_client(palace_a)
    ChromaBackend.make_client(palace_b)
    ChromaBackend.make_client(palace_a)  # already gated
    ChromaBackend.make_client(palace_b)  # already gated

    assert calls == [palace_a, palace_b]


# ── _client() cold-start gate (#1121, #1132, #1263) ──────────────────────


def test_client_quarantines_corrupt_segment_on_first_open(tmp_path, monkeypatch):
    """The instance ``_client()`` path must run ``quarantine_stale_hnsw``
    on first open, mirroring the ``make_client()`` static helper. Before
    PR #1173's wiring was extended here, CLI mining / search / repair /
    status all skipped the quarantine pass and would SIGSEGV on a stale
    HNSW segment (#1121, #1132, #1263)."""
    now = 1_700_000_000.0
    palace, seg = _make_palace_with_segment(
        tmp_path,
        hnsw_mtime=now - 7200,
        sqlite_mtime=now,
        meta_bytes=_CORRUPT_META,
    )

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    backend = ChromaBackend()
    try:
        backend._client(str(palace))
    finally:
        backend.close()

    assert not seg.exists(), "_client() should have quarantined the corrupt segment"
    quarantined_segments = []
    for palace_entry in palace.iterdir():
        is_quarantined = _DRIFT_SUFFIX in palace_entry.name or _CORRUPT_SUFFIX in palace_entry.name
        if is_quarantined:
            quarantined_segments.append(palace_entry)

    assert len(quarantined_segments) == 1
    quarantined_name = quarantined_segments[0].name
    assert quarantined_name.count(_CORRUPT_SUFFIX) == 1
    assert _DRIFT_SUFFIX not in quarantined_name


def test_client_quarantines_only_on_first_call_per_palace(tmp_path, monkeypatch):
    """Repeated ``_client()`` calls for the same palace re-run quarantine
    at most once — the ``_quarantined_paths`` gate prevents runtime
    thrash on hot paths (``_client()`` is hit on every backend op)."""
    palace_path = str(tmp_path / "palace")
    os.makedirs(palace_path, exist_ok=True)
    (Path(palace_path) / "chroma.sqlite3").write_text("")

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    calls: list[str] = []

    def _spy(path, stale_seconds=300.0):
        calls.append(path)
        return []

    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _spy)

    backend = ChromaBackend()
    try:
        backend._client(palace_path)
        backend._client(palace_path)
        backend._client(palace_path)
    finally:
        backend.close()

    assert calls == [palace_path], (
        "quarantine_stale_hnsw should fire once per palace per process from _client(), not on every call"
    )


def test_client_rearms_quarantine_on_mtime_change(tmp_path, monkeypatch):
    """When the DB file's mtime changes between ``_client()`` calls (external
    in-place write), the quarantine gate re-arms so HNSW checks run again.

    Before #1573, the gate was only cleared on *inode* change (full palace
    replacement); mtime-only changes left the gate armed, so long-running
    processes were blind to external drift."""
    palace_path = str(tmp_path / "palace")
    os.makedirs(palace_path, exist_ok=True)
    db_file = Path(palace_path) / "chroma.sqlite3"
    db_file.write_text("")

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    calls: list[str] = []

    def _spy(path, stale_seconds=300.0):
        calls.append(path)
        return []

    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _spy)

    backend = ChromaBackend()
    try:
        backend._client(palace_path)
        assert len(calls) == 1, "quarantine should fire on first open"

        _, cached_mtime = backend._freshness[palace_path]
        os.utime(str(db_file), (cached_mtime + 1.0, cached_mtime + 1.0))

        backend._client(palace_path)
        assert len(calls) == 2, "quarantine should re-fire after mtime change (gate re-armed)"
    finally:
        backend.close()


# ── _pin_hnsw_threads (per-process retrofit, separate from this PR's gate) ──


def test_pin_hnsw_threads_retrofits_legacy_collection(tmp_path):
    """Legacy collections (created without num_threads) get the retrofit applied."""
    palace_path = tmp_path / "legacy-palace"
    palace_path.mkdir()

    client = chromadb.PersistentClient(path=str(palace_path))
    col = client.create_collection(
        "mempalace_drawers",
        metadata={"hnsw:space": "cosine"},  # no num_threads — legacy
    )
    assert col.configuration_json.get("hnsw", {}).get("num_threads") is None

    _pin_hnsw_threads(col)

    assert col.configuration_json["hnsw"]["num_threads"] == 1


def test_pin_hnsw_threads_swallows_all_errors():
    """Retrofit never raises even when collection.modify explodes."""

    class _ExplodingCollection:
        def modify(self, *args, **kwargs):
            raise RuntimeError("boom")

    _pin_hnsw_threads(_ExplodingCollection())  # must not raise


def test_get_collection_applies_retrofit_on_existing_palace(tmp_path):
    """ChromaBackend.get_collection(create=False) applies the retrofit."""
    palace_path = tmp_path / "palace"
    palace_path.mkdir()

    # Simulate a legacy palace: create collection without num_threads
    bootstrap_client = chromadb.PersistentClient(path=str(palace_path))
    bootstrap_client.create_collection("mempalace_drawers", metadata={"hnsw:space": "cosine"})
    del bootstrap_client  # drop reference so a fresh client reopens cleanly

    wrapper = ChromaBackend().get_collection(
        str(palace_path),
        collection_name="mempalace_drawers",
        create=False,
    )

    assert wrapper._collection.configuration_json["hnsw"]["num_threads"] == 1


def test_get_collection_raises_palace_not_found_when_dir_missing(tmp_path):
    """create=False on a missing dir raises PalaceNotFoundError, not the
    new CollectionNotInitializedError. The two states must be distinguishable
    so callers can render state-specific messages (#1498)."""
    missing = tmp_path / "no-such-dir"
    with pytest.raises(PalaceNotFoundError) as excinfo:
        ChromaBackend().get_collection(
            str(missing),
            collection_name="mempalace_drawers",
            create=False,
        )
    # Must be the parent class, not the new subclass: dir is genuinely absent.
    assert not isinstance(excinfo.value, CollectionNotInitializedError)


def test_get_collection_raises_collection_not_initialized_on_empty_palace(tmp_path):
    """When the palace dir + DB exist but the collection has never been
    created, ChromaBackend.get_collection(create=False) raises the new
    CollectionNotInitializedError instead of leaking chromadb.NotFoundError
    (#1498)."""
    palace_path = tmp_path / "palace"
    palace_path.mkdir()
    # PersistentClient lazily creates chroma.sqlite3 — no collection yet.
    chromadb.PersistentClient(path=str(palace_path))
    assert (palace_path / "chroma.sqlite3").is_file()

    with pytest.raises(CollectionNotInitializedError) as excinfo:
        ChromaBackend().get_collection(
            str(palace_path),
            collection_name="mempalace_drawers",
            create=False,
        )
    # Backward-compat: subclass of PalaceNotFoundError (and FileNotFoundError).
    assert isinstance(excinfo.value, PalaceNotFoundError)
    assert isinstance(excinfo.value, FileNotFoundError)


def test_quarantine_invalid_hnsw_metadata_renames_missing_dimensionality(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump({"dimensionality": None, "id_to_label": {"a": 1}}, f)

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert ".corrupt-" in moved[0]
    assert not seg.exists()


def test_quarantine_invalid_hnsw_metadata_keeps_consistent_missing_dimensionality(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    (seg / "data_level0.bin").write_bytes(b"x" * 2048)
    (seg / "link_lists.bin").write_bytes(b"x" * 128)
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump(
            {
                "dimensionality": None,
                "total_elements_added": 2,
                "max_seq_id": None,
                "id_to_label": {"a": 1, "b": 2},
                "label_to_id": {1: "a", 2: "b"},
                "id_to_seq_id": {},
            },
            f,
        )

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert moved == []
    assert seg.exists()


def test_quarantine_invalid_hnsw_metadata_keeps_post_deletion_missing_dimensionality(tmp_path):
    """A deleted-from segment has total_elements_added > live label count (the
    counter is monotonic); that dim-None shape is recoverable, not corruption (#1710).
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    (seg / "data_level0.bin").write_bytes(b"x" * 2048)
    (seg / "link_lists.bin").write_bytes(b"x" * 128)
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump(
            {
                "dimensionality": None,
                "total_elements_added": 5,
                "max_seq_id": None,
                "id_to_label": {"a": 1, "b": 2},
                "label_to_id": {1: "a", 2: "b"},
                "id_to_seq_id": {},
            },
            f,
        )

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert moved == []
    assert seg.exists()


def test_quarantine_invalid_hnsw_metadata_renames_mismatched_missing_dimensionality(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    (seg / "data_level0.bin").write_bytes(b"x" * 2048)
    (seg / "link_lists.bin").write_bytes(b"x" * 128)
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump(
            {
                "dimensionality": None,
                "total_elements_added": 2,
                "max_seq_id": None,
                "id_to_label": {"a": 1, "b": 2},
                "label_to_id": {1: "b", 2: "a"},
                "id_to_seq_id": {},
            },
            f,
        )

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert ".corrupt-" in moved[0]
    assert not seg.exists()


def test_quarantine_invalid_hnsw_metadata_allows_uninitialized_segment(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump({"dimensionality": None, "id_to_label": {}}, f)

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert moved == []
    assert seg.exists()


def test_quarantine_invalid_hnsw_metadata_rejects_non_dict_id_to_label(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump({"dimensionality": 8, "id_to_label": ["a", "b"]}, f)

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert ".corrupt-" in moved[0]
    assert not seg.exists()


def test_quarantine_invalid_hnsw_metadata_rejects_non_schema_payload(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump(["not", "a", "metadata", "object"], f)

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert ".corrupt-" in moved[0]
    assert not seg.exists()


def _dangerous_pickle_payload_executed():
    raise AssertionError("unsafe pickle payload executed")


class _DangerousPickle:
    def __reduce__(self):
        return (_dangerous_pickle_payload_executed, ())


def test_quarantine_invalid_hnsw_metadata_rejects_unsafe_pickle(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    with open(seg / "index_metadata.pickle", "wb") as f:
        pickle.dump(_DangerousPickle(), f)

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert ".corrupt-" in moved[0]
    assert not seg.exists()


def test_quarantine_invalid_hnsw_metadata_skips_transient_read_errors(tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(b"partial")

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load",
        lambda path: (_ for _ in ()).throw(EOFError("flush in progress")),
    )

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert moved == []
    assert seg.exists()


def test_quarantine_invalid_hnsw_metadata_skips_truncated_pickle(tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(b"partial")

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load",
        lambda path: (_ for _ in ()).throw(pickle.UnpicklingError("pickle data was truncated")),
    )

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert moved == []
    assert seg.exists()


# Pickle opcodes that raise ``AttributeError: 'int' object has no attribute
# 'append'`` on load: push int 5, push int 6, APPEND tries ``5.append(6)``.
# A torn ``index_metadata.pickle`` read mid-rewrite produces exactly this
# failure (#2897) — it is not a truncated-pickle error, so the old guard
# quarantined the segment on first sight.
_TORN_PICKLE_ATTRIBUTE_ERROR = b"\x80\x02K\x05K\x06a."
_TORN_PICKLE_ATTRIBUTE_ERROR_ALT = b"\x80\x02K\x07K\x08a."


def test_quarantine_invalid_hnsw_metadata_renames_stable_torn_pickle_attribute_error(tmp_path):
    """A torn pickle that stays byte-identical is still quarantined (#2897).

    The stability gate only protects files that are moving; settled bytes
    that keep failing the same way are genuine corruption.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    (seg / "index_metadata.pickle").write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR)

    moved = quarantine_invalid_hnsw_metadata(str(palace))

    assert len(moved) == 1
    assert ".corrupt-" in moved[0]
    assert not seg.exists()


def test_quarantine_invalid_hnsw_metadata_skips_live_writer_rewrite(tmp_path):
    """A writer rewriting the pickle in place is never quarantined (#2897).

    The guard scans while the writer alternates torn bytes; the segment
    must survive and the writer must be able to finish with valid metadata
    instead of dying with FileNotFoundError on a renamed directory.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR)

    stop = threading.Event()
    errors = []

    def _rewrite_while_scanning():
        toggle = False
        while not stop.is_set():
            try:
                meta.write_bytes(
                    _TORN_PICKLE_ATTRIBUTE_ERROR if toggle else _TORN_PICKLE_ATTRIBUTE_ERROR_ALT
                )
            except OSError as exc:  # the test records writer failures
                errors.append(exc)
                return
            toggle = not toggle

    writer = threading.Thread(target=_rewrite_while_scanning, daemon=True)
    writer.start()
    try:
        moved = quarantine_invalid_hnsw_metadata(str(palace))
    finally:
        stop.set()
        writer.join(timeout=5)

    assert moved == []
    assert seg.exists()
    assert errors == []

    with open(meta, "wb") as f:
        pickle.dump({"dimensionality": 8, "id_to_label": {}}, f)
    assert pickle.loads(meta.read_bytes()) == {"dimensionality": 8, "id_to_label": {}}


@pytest.mark.parametrize(
    "error",
    [
        EOFError("flush in progress"),
        OSError("read interrupted"),
        pickle.UnpicklingError("pickle data was truncated"),
        pickle.UnpicklingError("pickle exhausted before end of frame: ran out of input"),
    ],
)
def test_load_hnsw_metadata_stable_transient_errors_skip_without_delay(
    tmp_path, monkeypatch, error
):
    """Known-transient read errors skip quarantine with no stability delay."""
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(b"partial")

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load",
        lambda path: (_ for _ in ()).throw(error),
    )
    sleeps = []

    outcome, value = _load_hnsw_metadata_stable(str(meta), sleep=lambda s: sleeps.append(s))

    assert outcome == "transient"
    assert value is None
    assert sleeps == []


def test_load_hnsw_metadata_stable_returns_uncertain_when_bytes_change(tmp_path, monkeypatch):
    """A file that moves between stability checks is uncertain, not corrupt."""
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR)

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load",
        lambda path: (_ for _ in ()).throw(
            AttributeError("'int' object has no attribute 'append'")
        ),
    )

    def _rewrite_during_sleep(seconds):
        meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR_ALT)

    outcome, value = _load_hnsw_metadata_stable(str(meta), sleep=_rewrite_during_sleep)

    assert outcome == "uncertain"
    assert value is None


def test_load_hnsw_metadata_stable_spots_same_stat_rewrite(tmp_path, monkeypatch):
    """The sha256 snapshot catches a rewrite that keeps size and mtime.

    A rewrite landing with the same size and a restored mtime leaves the
    stat signature identical, so only the content hash can tell the file
    moved. Without it the guard would quarantine a live rewrite.
    """
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR)
    stat = os.stat(meta)

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load",
        lambda path: (_ for _ in ()).throw(
            AttributeError("'int' object has no attribute 'append'")
        ),
    )

    def _rewrite_with_same_stat(seconds):
        meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR_ALT)
        os.utime(meta, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    outcome, value = _load_hnsw_metadata_stable(str(meta), sleep=_rewrite_with_same_stat)

    assert outcome == "uncertain"
    assert value is None


def test_load_hnsw_metadata_stable_quarantines_after_bounded_attempts(tmp_path, monkeypatch):
    """A stable file that keeps failing is corrupt after exactly 6 checks."""
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR)

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load",
        lambda path: (_ for _ in ()).throw(
            AttributeError("'int' object has no attribute 'append'")
        ),
    )
    sleeps = []

    outcome, value = _load_hnsw_metadata_stable(str(meta), sleep=lambda s: sleeps.append(s))

    assert outcome == "corrupt"
    assert "'int' object has no attribute 'append'" in value
    assert sleeps == [_HNSW_METADATA_STABILITY_DELAY_SECONDS] * _HNSW_METADATA_STABILITY_ATTEMPTS


def test_load_hnsw_metadata_stable_returns_loaded_when_retry_succeeds(tmp_path, monkeypatch):
    """A load that succeeds on retry is healthy; no further checks run."""
    palace = tmp_path / "palace"
    palace.mkdir()
    seg = palace / "abcd-1234-5678"
    seg.mkdir()
    meta = seg / "index_metadata.pickle"
    meta.write_bytes(_TORN_PICKLE_ATTRIBUTE_ERROR)

    calls = []

    def _fail_once_then_load(path):
        calls.append(path)
        if len(calls) == 1:
            raise AttributeError("'int' object has no attribute 'append'")
        return {"dimensionality": 8, "id_to_label": {}}

    monkeypatch.setattr(
        "mempalace.backends.chroma._SafePersistentDataUnpickler.load", _fail_once_then_load
    )
    sleeps = []

    outcome, value = _load_hnsw_metadata_stable(str(meta), sleep=lambda s: sleeps.append(s))

    assert outcome == "loaded"
    assert value == {"dimensionality": 8, "id_to_label": {}}
    assert len(sleeps) == 1


def test_chroma_backend_preflights_metadata_before_persistent_client(tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    calls = []

    def _record(name):
        def inner(path, *args, **kwargs):
            calls.append((name, path))
            return [] if name != "blob" else None

        return inner

    monkeypatch.setattr(
        "mempalace.backends.chroma._fix_missing_collection_type", _record("collection_type")
    )
    monkeypatch.setattr("mempalace.backends.chroma._fix_blob_seq_ids", _record("blob"))
    monkeypatch.setattr(
        "mempalace.backends.chroma.quarantine_invalid_hnsw_metadata", _record("invalid")
    )
    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _record("stale"))

    class DummyClient:
        pass

    monkeypatch.setattr(
        "mempalace.backends.chroma.chromadb.PersistentClient",
        lambda path, settings=None: DummyClient(),
    )

    backend = ChromaBackend()
    backend._client(str(palace))

    assert calls == [
        ("collection_type", str(palace)),
        ("blob", str(palace)),
        ("invalid", str(palace)),
        ("stale", str(palace)),
    ]


def test_chroma_backend_quarantine_rearms_on_mtime_refresh(tmp_path, monkeypatch):
    """When the DB mtime changes between ``_client()`` calls, the quarantine
    gate re-arms and the HNSW safety checks run again (#1573)."""
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("")
    calls = []

    def _record(name):
        def inner(path, *args, **kwargs):
            calls.append((name, path))
            return [] if name != "blob" else None

        return inner

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())
    monkeypatch.setattr(
        "mempalace.backends.chroma._fix_missing_collection_type", _record("collection_type")
    )
    monkeypatch.setattr("mempalace.backends.chroma._fix_blob_seq_ids", _record("blob"))
    monkeypatch.setattr(
        "mempalace.backends.chroma.quarantine_invalid_hnsw_metadata", _record("invalid")
    )
    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _record("stale"))

    class DummyClient:
        pass

    monkeypatch.setattr(
        "mempalace.backends.chroma.chromadb.PersistentClient",
        lambda path, settings=None: DummyClient(),
    )

    backend = ChromaBackend()
    stats = iter([(1, 1.0), (1, 1.0), (1, 2.0), (1, 2.0)])
    monkeypatch.setattr(backend, "_db_stat", lambda path: next(stats))

    backend._client(str(palace))
    backend._client(str(palace))

    assert calls == [
        ("collection_type", str(palace)),
        ("blob", str(palace)),
        ("invalid", str(palace)),
        ("stale", str(palace)),
        ("collection_type", str(palace)),
        ("blob", str(palace)),
        ("invalid", str(palace)),
        ("stale", str(palace)),
    ]


def test_chroma_backend_requarantines_after_inode_replacement(tmp_path, monkeypatch):
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("")
    calls = []

    def _record(name):
        def inner(path, *args, **kwargs):
            calls.append((name, path))
            return [] if name != "blob" else None

        return inner

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())
    monkeypatch.setattr(
        "mempalace.backends.chroma._fix_missing_collection_type", _record("collection_type")
    )
    monkeypatch.setattr("mempalace.backends.chroma._fix_blob_seq_ids", _record("blob"))
    monkeypatch.setattr(
        "mempalace.backends.chroma.quarantine_invalid_hnsw_metadata", _record("invalid")
    )
    monkeypatch.setattr("mempalace.backends.chroma.quarantine_stale_hnsw", _record("stale"))

    class DummyClient:
        pass

    monkeypatch.setattr(
        "mempalace.backends.chroma.chromadb.PersistentClient",
        lambda path, settings=None: DummyClient(),
    )

    backend = ChromaBackend()
    stats = iter([(1, 1.0), (1, 1.0), (2, 2.0), (2, 2.0)])
    monkeypatch.setattr(backend, "_db_stat", lambda path: next(stats))

    backend._client(str(palace))
    backend._client(str(palace))

    assert calls == [
        ("collection_type", str(palace)),
        ("blob", str(palace)),
        ("invalid", str(palace)),
        ("stale", str(palace)),
        ("collection_type", str(palace)),
        ("blob", str(palace)),
        ("invalid", str(palace)),
        ("stale", str(palace)),
    ]


def test_chroma_backend_resets_system_cache_on_inode_change(tmp_path, monkeypatch):
    """#2028/#2375: drain owned clients, clear the cache, then reopen."""
    palace = tmp_path / "palace"
    palace.mkdir()
    (palace / "chroma.sqlite3").write_text("")
    other_palace = tmp_path / "other-palace"
    events = []

    # Neutralize the on-disk HNSW pre-checks so this test exercises only the
    # client-close / cache-reset / client-rebuild ordering.
    for name in (
        "_fix_missing_collection_type",
        "_fix_blob_seq_ids",
        "quarantine_invalid_hnsw_metadata",
        "quarantine_stale_hnsw",
    ):
        monkeypatch.setattr(
            f"mempalace.backends.chroma.{name}",
            lambda path, *args, **kwargs: [],
        )

    monkeypatch.setattr(ChromaBackend, "_quarantined_paths", set())

    class DummyClient:
        def __init__(self, label):
            self.label = label

        def close(self):
            events.append(("close", self.label))

    def record_open(path, settings=None):
        events.append(("open", path))
        return DummyClient(path)

    monkeypatch.setattr(
        "mempalace.backends.chroma.chromadb.PersistentClient",
        record_open,
    )

    from chromadb.api.client import SharedSystemClient

    def record_clear(*args, **kwargs):
        events.append(("clear", None))

    monkeypatch.setattr(
        SharedSystemClient,
        "clear_system_cache",
        record_clear,
    )

    backend = ChromaBackend()

    # _db_stat is called before each decision and after each open. The second
    # call observes an external inode change.
    stats = iter([(1, 1.0), (1, 1.0), (2, 2.0), (2, 2.0)])
    monkeypatch.setattr(backend, "_db_stat", lambda path: next(stats))

    try:
        backend._client(str(palace))
        backend._clients[str(other_palace)] = DummyClient(str(other_palace))
        backend._freshness[str(other_palace)] = (7, 7.0)

        backend._client(str(palace))

        assert events == [
            ("open", str(palace)),
            ("close", str(palace)),
            ("close", str(other_palace)),
            ("clear", None),
            ("open", str(palace)),
        ]
        assert set(backend._clients) == {str(palace)}
        assert set(backend._freshness) == {str(palace)}
    finally:
        backend.close()


def test_explain_ef_mismatch_recognizes_chromadb_conflict():
    """When ChromaDB rejects a collection read due to an EF-name mismatch
    (user changed MEMPALACE_EMBEDDING_MODEL on an existing palace), the
    backend wraps the bare ValueError with a message that tells the user
    how to recover. Without this, users hit a stack trace and don't know
    rebuild-index exists."""
    err = ValueError(
        "An embedding function already exists in the collection configuration, "
        "and a new one is provided. Embedding function conflict: new: "
        "embeddinggemma_300m vs persisted: default"
    )
    msg = ChromaBackend._explain_ef_mismatch(err, "/tmp/palace.db")
    assert msg is not None
    assert "/tmp/palace.db" in msg
    assert "MEMPALACE_EMBEDDING_MODEL" in msg
    assert "mempalace --palace /tmp/palace.db repair rebuild-index" in msg


def test_explain_ef_mismatch_also_offers_a_separate_palace_rebuild():
    """Same two re-embed routes as the identity-mismatch hint: in place, or
    into a separate palace with ``--mode from-sqlite``."""
    err = ValueError("Embedding function conflict: new: embeddinggemma2 vs persisted: default")
    msg = ChromaBackend._explain_ef_mismatch(err, "/tmp/palace.db")
    assert "mempalace --palace /tmp/palace.db repair rebuild-index" in msg
    assert (
        "mempalace --palace <new-palace> repair --mode from-sqlite --source /tmp/palace.db" in msg
    )


def test_explain_ef_mismatch_prints_a_windows_path_as_typed():
    """Eve's GPU recheck on Windows: the message formatted the path with
    ``!r``, so ``search`` showed it quoted, with every backslash doubled."""
    err = ValueError("Embedding function conflict: new: embeddinggemma2 vs persisted: default")
    path = r"C:\Users\igorl\.mempalace\palace"
    msg = ChromaBackend._explain_ef_mismatch(err, path)
    first_line = msg.splitlines()[0]
    assert first_line == rf"Embedding model mismatch reading palace at {path}."
    assert "\\\\" not in msg


def test_explain_ef_mismatch_returns_none_for_unrelated_errors():
    """Don't paper over unrelated ValueErrors with the EF-mismatch message —
    the caller needs to re-raise unmodified so debugging stays sane."""
    err = ValueError("Some other ChromaDB problem")
    assert ChromaBackend._explain_ef_mismatch(err, "/tmp/palace.db") is None


def test_get_collection_translates_ef_mismatch_to_helpful_error(tmp_path):
    """End-to-end: create a palace with the default EF, then try to read it
    with a different EF name and confirm we surface the rebuild-index hint."""
    backend = ChromaBackend()
    palace_path = str(tmp_path / "palace")
    os.makedirs(palace_path, exist_ok=True)

    # Create the collection using the default (minilm-based) EF.
    coll = backend.get_collection(palace_path, "drawers", create=True)
    coll.add(documents=["seed"], ids=["1"])

    # Now swap in an incompatible EF name (simulates the user setting
    # MEMPALACE_EMBEDDING_MODEL=embeddinggemma without rebuild-index).
    class _ConflictingEF:
        @staticmethod
        def name() -> str:
            return "embeddinggemma_300m"

        def __call__(self, input):
            return [[0.0] * _TEST_EMBED_DIM for _ in input]

    original_resolver = backend._resolve_embedding_function
    backend._resolve_embedding_function = lambda **_: _ConflictingEF()
    # Drop the cached client so the next call goes through the open path.
    backend.close_palace(palace_path)

    try:
        with pytest.raises(ValueError, match=r"rebuild-index") as excinfo:
            backend.get_collection(palace_path, "drawers", create=False)
        # A ValueError subclass, so callers like `mine` can report it cleanly.
        from mempalace.backends.base import EmbeddingFunctionMismatchError

        assert isinstance(excinfo.value, EmbeddingFunctionMismatchError)
        assert "unset MEMPALACE_EMBEDDING_MODEL" not in str(excinfo.value)
    finally:
        backend._resolve_embedding_function = original_resolver
        backend.close_palace(palace_path)


def test_palace_get_collection_uses_configured_collection_name(monkeypatch):
    from mempalace import palace

    captured = {}

    def fake_get_collection(palace_path, collection_name=None, create=False):
        captured["palace_path"] = palace_path
        captured["collection_name"] = collection_name
        captured["create"] = create
        return object()

    monkeypatch.setattr(palace._DEFAULT_BACKEND, "get_collection", fake_get_collection)
    monkeypatch.setattr("mempalace.config.get_configured_collection_name", lambda: "custom_drawers")

    palace.get_collection("/palace", create=False)

    assert captured == {
        "palace_path": "/palace",
        "collection_name": "custom_drawers",
        "create": False,
    }


def test_chroma_client_opened_before_a_system_reset_is_reopened(monkeypatch):
    """A client from before another owner's System reset reads a discarded
    segment even when chroma.sqlite3's stat is unchanged. It is reopened, and
    dropped without close(): Chroma's maps now point at the replacement."""
    from unittest.mock import patch

    backend = ChromaBackend()
    key = "/synthetic-palace"
    closed = []

    class _Old:
        def close(self):
            closed.append(1)

    old = _Old()
    backend._clients[key] = old
    backend._freshness[key] = (123, 456.0)
    backend._system_generation[key] = chroma_module.chroma_system_generation()
    fresh = object()
    with (
        patch.object(chroma_module, "_SYSTEM_GENERATION", chroma_module._SYSTEM_GENERATION + 1),
        patch.object(backend, "_db_stat", return_value=(123, 456.0)),
        patch.object(chroma_module.os.path, "isfile", return_value=True),
        patch.object(ChromaBackend, "_prepare_palace_for_open", staticmethod(lambda p: None)),
        patch.object(chroma_module.chromadb, "PersistentClient", return_value=fresh),
        patch.object(chroma_module, "_clear_chroma_system_cache") as reset,
    ):
        assert backend._client_locked(key) is fresh
    assert closed == []
    reset.assert_not_called()  # the reset already happened; no second one


def test_chroma_reset_by_another_owner_reopens_backend_and_keeps_its_client(tmp_path):
    """Two owners on one palace: one resets the shared System (as after a peer
    write) and reopens. The other must not keep its pre-reset client, and
    reopening it must not discard the first owner's replacement System."""
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    first, second = ChromaBackend(), ChromaBackend()
    try:
        col = first.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
        col.add(ids=["a"], documents=["alpha"], embeddings=[[0.1, 0.2, 0.3, 0.4]])
        stale_client = first._client(str(palace))

        chroma_module._clear_chroma_system_cache()
        assert first._clients == {}, "reset left the other owner's client open"
        fresh = second.get_collection(palace=ref, collection_name="mempalace_drawers")
        assert fresh.count() == 1

        assert first._client(str(palace)) is not stale_client
        reopened = first.get_collection(palace=ref, collection_name="mempalace_drawers")
        reopened.add(ids=["b"], documents=["beta"], embeddings=[[0.4, 0.3, 0.2, 0.1]])
        assert sorted(fresh.get(ids=["a", "b"]).ids) == ["a", "b"]
    finally:
        first.close()
        second.close()


def _palace_with_one_drawer(tmp_path):
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    backend = ChromaBackend()
    col = backend.get_collection(palace=ref, collection_name="mempalace_drawers", create=True)
    col.add(ids=["a"], documents=["alpha"], embeddings=[[0.1, 0.2, 0.3, 0.4]])
    return backend, ref, col


def _count_collection_opens(monkeypatch, backend):
    """Count ``backend.get_collection`` calls, passing each one through."""
    opened = []
    real = backend.get_collection

    def counting(*args, **kwargs):
        opened.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(backend, "get_collection", counting)
    return opened


def _reset_as_the_next_starts(monkeypatch, method):
    """Make the next chromadb ``Collection.<method>`` call reset the shared
    System just before it reaches its client, as another request does when it
    notices a peer's write at that moment. Returns each attempt's outcome."""
    from chromadb.api.models.Collection import Collection

    real = getattr(Collection, method)
    attempts = []

    def cut_off(self, *args, **kwargs):
        if not attempts:
            chroma_module._clear_chroma_system_cache()
        try:
            result = real(self, *args, **kwargs)
        except Exception:
            attempts.append("raised")
            raise
        attempts.append("ok")
        return result

    monkeypatch.setattr(Collection, method, cut_off)
    return attempts


def test_chroma_handle_keeps_working_after_another_owner_resets_the_system(tmp_path, monkeypatch):
    """A handle taken before another owner resets the shared System (as after a
    peer write) keeps answering although the reset closed the client it came
    from: it reopens once, not again for every call after."""
    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        opened = _count_collection_opens(monkeypatch, backend)
        chroma_module._clear_chroma_system_cache()

        assert col.count() == 1
        col.upsert(ids=["b"], documents=["beta"], embeddings=[[0.4, 0.3, 0.2, 0.1]])
        assert sorted(col.get(ids=["a", "b"]).ids) == ["a", "b"]
        assert opened == [1]
    finally:
        backend.close()


def test_chroma_handle_does_not_reopen_while_the_system_is_unchanged(tmp_path, monkeypatch):
    """Without a reset the handle keeps its collection; opening it again would
    re-run the HNSW-thread pin, a modify() that can write chroma.sqlite3."""
    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        opened = _count_collection_opens(monkeypatch, backend)
        for _ in range(3):
            assert col.count() == 1
            col.upsert(ids=["a"], documents=["alpha again"], embeddings=[[0.1, 0.2, 0.3, 0.4]])
            assert col.get(ids=["a"]).documents == ["alpha again"]
        assert opened == []
    finally:
        backend.close()


def test_chroma_handle_runs_an_operation_again_when_a_reset_cut_it_off(tmp_path, monkeypatch):
    """A reset that lands as an operation starts closes the client before
    chromadb reaches it; the operation runs once more on the reopened collection."""
    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        attempts = _reset_as_the_next_starts(monkeypatch, "count")
        assert col.count() == 1
        assert attempts == ["raised", "ok"]
    finally:
        backend.close()


def test_chroma_handle_does_not_retry_an_error_no_reset_explains(tmp_path, monkeypatch):
    """Only a reset that completed during the call earns a second attempt; any
    other failure reaches the caller as it was, without reopening."""
    from chromadb.api.models.Collection import Collection

    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        opened = _count_collection_opens(monkeypatch, backend)
        attempts = []

        def failing_get(self, *args, **kwargs):
            attempts.append(1)
            raise ValueError("the store refused this read")

        monkeypatch.setattr(Collection, "get", failing_get)
        with pytest.raises(ValueError, match="the store refused this read"):
            col.get(ids=["a"])
        assert attempts == [1]
        assert opened == []
    finally:
        backend.close()


def test_chroma_handle_does_not_retry_a_failure_right_after_it_reopened(tmp_path, monkeypatch):
    """A handle that reopened at the start of a call (the reset came before it)
    runs a failing operation once: that failure is not the reset's."""
    from chromadb.api.models.Collection import Collection

    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        chroma_module._clear_chroma_system_cache()
        opened = _count_collection_opens(monkeypatch, backend)
        attempts = []

        def failing_get(self, *args, **kwargs):
            attempts.append(1)
            raise ValueError("the store refused this read")

        monkeypatch.setattr(Collection, "get", failing_get)
        with pytest.raises(ValueError, match="the store refused this read"):
            col.get(ids=["a"])
        assert opened == [1]
        assert attempts == [1]
    finally:
        backend.close()


def test_chroma_handle_gets_another_attempt_when_a_reset_lands_inside_its_reopen(
    tmp_path, monkeypatch
):
    """The reopen itself can be cut off: another owner resets after the backend
    took its client and before it opened the collection on it."""
    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        chroma_module._clear_chroma_system_cache()
        real_client = backend._client
        opened = []
        resets = []

        def client_while_another_owner_resets(palace_path):
            client = real_client(palace_path)
            opened.append(client)
            if not resets:
                resets.append(1)
                chroma_module._clear_chroma_system_cache()
            return client

        monkeypatch.setattr(backend, "_client", client_while_another_owner_resets)
        assert col.count() == 1
        assert resets == [1]
        assert len(opened) == 2
    finally:
        backend.close()


def test_chroma_handle_opened_while_another_owner_resets_still_works(tmp_path, monkeypatch):
    """A reset can land after the backend took its client and before the handle
    exists (another thread noticed a peer's write). The handle must still know
    it belongs to the client the reset closed."""
    backend, ref, col = _palace_with_one_drawer(tmp_path)
    try:
        real_pin = chroma_module._pin_hnsw_threads
        resets = []

        def pin_while_another_owner_resets(collection):
            real_pin(collection)
            if not resets:
                resets.append(1)
                chroma_module._clear_chroma_system_cache()

        monkeypatch.setattr(chroma_module, "_pin_hnsw_threads", pin_while_another_owner_resets)
        opened = backend.get_collection(palace=ref, collection_name="mempalace_drawers")

        assert resets == [1]
        assert opened.count() == 1
    finally:
        backend.close()


def test_chroma_handle_add_cut_off_by_a_reset_lands_once(tmp_path, monkeypatch):
    """Chroma ignores an ``add`` of an id it already holds, so an ``add`` that
    wrote and was then cut off by a reset runs again like any other call, and
    lands once."""
    from chromadb.api.models.Collection import Collection

    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        real_add = Collection.add
        attempts = []

        def add_then_cut_off(self, *args, **kwargs):
            attempts.append(1)
            result = real_add(self, *args, **kwargs)
            if len(attempts) == 1:
                chroma_module._clear_chroma_system_cache()
                raise RuntimeError("cut off after the write")
            return result

        monkeypatch.setattr(Collection, "add", add_then_cut_off)
        col.add(ids=["b"], documents=["beta"], embeddings=[[0.4, 0.3, 0.2, 0.1]])
        assert attempts == [1, 1]
        assert col.count() == 2
        assert col.get(ids=["b"]).documents == ["beta"]
    finally:
        backend.close()


def test_chroma_handle_does_not_recreate_a_deleted_collection(tmp_path):
    """Reopening never creates: a collection deleted before the reset stays
    gone, and the call fails instead of answering from an empty new one."""
    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        backend.delete_collection(str(tmp_path / "palace"), "mempalace_drawers")
        chroma_module._clear_chroma_system_cache()
        with pytest.raises(CollectionNotInitializedError):
            col.count()
    finally:
        backend.close()


def test_chroma_caller_vector_handle_reopens_with_its_options(tmp_path):
    """A caller-vector collection reopens as one: still without an embedding
    function after the reset."""
    palace = tmp_path / "palace"
    ref = PalaceRef(id=str(palace), local_path=str(palace))
    backend = ChromaBackend()
    options = {"caller_vectors": True, "hnsw_space": "cosine"}
    try:
        col = backend.get_collection(
            palace=ref, collection_name="vectors", create=True, options=options
        )
        col.upsert(ids=["v"], documents=["a vector"], embeddings=[[1.0, 0.0, 0.0]])
        chroma_module._clear_chroma_system_cache()

        found = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=1)
        assert found.ids == [["v"]]
        assert getattr(col._collection, "_embedding_function", None) is None
    finally:
        backend.close()


def test_chroma_created_collection_handle_reopens_after_a_reset(tmp_path, monkeypatch):
    """``create_collection`` hands repair a handle it keeps for a whole rebuild.
    After a reset it reopens the collection it created (#2622), without
    creating it a second time."""
    palace = tmp_path / "palace"
    backend = ChromaBackend()
    try:
        col = backend.create_collection(str(palace), "rebuilt")
        col.add(ids=["a"], documents=["alpha"], embeddings=[[0.1, 0.2, 0.3, 0.4]])
        opened = _count_collection_opens(monkeypatch, backend)
        chroma_module._clear_chroma_system_cache()

        col.add(ids=["b"], documents=["beta"], embeddings=[[0.4, 0.3, 0.2, 0.1]])
        assert sorted(col.get(ids=["a", "b"]).ids) == ["a", "b"]
        assert opened == [1]
    finally:
        backend.close()


@pytest.mark.parametrize("method", ["get", "query"])
def test_chroma_handle_document_filtered_read_reopens_after_a_reset(tmp_path, method):
    """A ``where_document`` read refills from chromadb in a loop of its own;
    each round goes through the handle's reopen like a plain read (#2622)."""
    backend, _ref, col = _palace_with_one_drawer(tmp_path)
    try:
        chroma_module._clear_chroma_system_cache()
        where_document = {"$contains": "alpha"}
        if method == "get":
            assert col.get(where_document=where_document).ids == ["a"]
        else:
            found = col.query(
                query_embeddings=[[0.1, 0.2, 0.3, 0.4]],
                n_results=1,
                where_document=where_document,
            )
            assert found.ids == [["a"]]
    finally:
        backend.close()
