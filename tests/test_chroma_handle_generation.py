"""Independent synthetic lifecycle regressions for issue #2622 / PR #2623.

No native crash, large corpus, model or live-palace fixture is required.
"""

import pytest

from mempalace.backends import (
    CollectionNotInitializedError,
    PalaceRef,
    chroma as chroma_module,
    chroma as module,
)
from mempalace.backends.base import BackendClosedError
from mempalace.backends.chroma import ChromaBackend


@pytest.fixture
def held(tmp_path):
    backend = module.ChromaBackend()
    palace = str(tmp_path / "palace")
    collection = backend.get_collection(palace, "drawers", create=True)
    collection.add(ids=["before"], documents=["Exact original."], embeddings=[[1.0, 0.0]])
    try:
        yield backend, palace, collection
    finally:
        backend.close()


def test_held_handle_reads_and_writes_after_completed_system_reset(held):
    backend, palace, collection = held
    assert collection.count() == 1
    assert module._clear_chroma_system_cache()

    assert collection.count() == 1
    assert collection.get(ids=["before"]).documents == ["Exact original."]
    collection.upsert(ids=["after"], documents=["Exact second."], embeddings=[[0.0, 1.0]])
    assert backend.get_collection(palace, "drawers").count() == 2
    assert collection.get(ids=["after"]).documents == ["Exact second."]


def test_reset_does_not_recreate_deleted_collection(held):
    backend, palace, collection = held
    backend._client(palace).delete_collection("drawers")
    assert module._clear_chroma_system_cache()

    with pytest.raises(CollectionNotInitializedError):
        collection.count()
    assert backend._client(palace).list_collections() == []


def test_reset_does_not_reopen_explicitly_closed_owner(held):
    backend, _, collection = held
    backend.close()
    assert module._clear_chroma_system_cache()
    with pytest.raises(BackendClosedError, match="closed"):
        collection.count()


# Backend regression cases adapted (write replay assertion changed) from PR #2623, mvalentsev and domiscd, head 6625e996129f909e567430b1ed800769b8ddaefa.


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


def test_chroma_handle_does_not_replay_add_after_write_and_reset(tmp_path, monkeypatch):
    """A reset after a committed add must surface its error, never replay the write."""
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
        with pytest.raises(RuntimeError, match="cut off after the write"):
            col.add(ids=["b"], documents=["beta"], embeddings=[[0.4, 0.3, 0.2, 0.1]])
        assert attempts == [1]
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


@pytest.mark.parametrize("changed", ["collection_name", "palace_path"])
def test_session_handle_cannot_follow_scope_switch(held, monkeypatch, changed):
    """A completed reset must not redirect a held writer to a different collection."""
    from types import SimpleNamespace

    from mempalace import mcp_server

    backend, palace, original = held
    other = backend.get_collection(palace, "other_drawers", create=True)
    other.add(ids=["other"], documents=["Other namespace."], embeddings=[[1.0, 0.0]])
    config = SimpleNamespace(palace_path=palace, collection_name="drawers")
    monkeypatch.setattr(mcp_server, "_config", config)
    monkeypatch.setattr(mcp_server, "_client_system_generation", module.chroma_system_generation())
    session_handle = mcp_server._wrap_session_collection(original._collection)
    opens = []

    def reopen_selected(create=False):
        opens.append(config.collection_name)
        return backend.get_collection(palace, config.collection_name, create=create)

    monkeypatch.setattr(mcp_server, "_get_collection", reopen_selected)
    setattr(config, changed, "other_drawers" if changed == "collection_name" else palace + "-other")
    assert module._clear_chroma_system_cache()

    with pytest.raises(RuntimeError, match="cannot reopen"):
        session_handle.upsert(ids=["stray"], documents=["Must stay out."], embeddings=[[0.0, 1.0]])
    assert opens == [], "the wrong namespace must be refused before it is opened"
    assert other.get(ids=["stray"]).ids == []


@pytest.mark.parametrize("method", ["upsert", "update", "delete"])
def test_partial_write_error_is_not_replayed_after_reset(held, monkeypatch, method):
    from chromadb.api.models.Collection import Collection

    _, _, collection = held
    original = getattr(Collection, method)
    attempts = []

    def written_then_disconnected(raw, **kwargs):
        attempts.append(kwargs)
        original(raw, **kwargs)
        assert module._clear_chroma_system_cache()
        raise RuntimeError("write outcome requires reconciliation")

    monkeypatch.setattr(Collection, method, written_then_disconnected)
    kwargs = {"ids": ["before"]}
    if method == "upsert":
        kwargs.update(documents=["Changed once."], embeddings=[[0.0, 1.0]])
    elif method == "update":
        kwargs["metadatas"] = [{"status": "changed once"}]

    with pytest.raises(RuntimeError, match="requires reconciliation"):
        getattr(collection, method)(**kwargs)
    assert len(attempts) == 1
    result = collection.get(ids=["before"])
    if method == "delete":
        assert result.ids == []
    elif method == "upsert":
        assert result.documents == ["Changed once."]
    else:
        assert result.metadatas[0]["status"] == "changed once"


def test_invalid_write_is_rejected_before_reopening(held, monkeypatch):
    backend, _, collection = held
    assert module._clear_chroma_system_cache()
    opens = []

    def must_not_open(*args, **kwargs):
        opens.append(1)
        raise AssertionError("invalid write reached collection reopen")

    monkeypatch.setattr(backend, "get_collection", must_not_open)
    with pytest.raises(ValueError):
        collection.add(ids=["only-one"], documents=["one", "two"])
    assert opens == []


def test_metadata_guard_still_refuses_before_native_write_after_reset(held, monkeypatch):
    from chromadb.api.models.Collection import Collection

    _, _, collection = held
    assert module._clear_chroma_system_cache()
    writes = []

    def must_not_write(*args, **kwargs):
        writes.append(1)
        raise AssertionError("metadata mismatch reached native write")

    monkeypatch.setattr(Collection, "upsert", must_not_write)
    with pytest.raises(ValueError, match="Metadata changed"):
        collection._upsert_with_metadata_guard(
            expected={"before": {"not-current": True}},
            documents=["Must not publish."],
            ids=["before"],
            metadatas=[{"updated": True}],
            embeddings=[[0.0, 1.0]],
        )
    assert writes == []


def test_real_session_handle_reopens_for_read_and_single_write(
    config, palace_path, kg, monkeypatch
):
    from _mcp_server_helpers import _patch_mcp_server

    from mempalace import mcp_server

    backend = module.ChromaBackend()
    try:
        seed = backend.get_collection(palace_path, config.collection_name, create=True)
        seed.add(ids=["seed"], documents=["Before reset."], embeddings=[[1.0, 0.0]])
    finally:
        backend.close()
    _patch_mcp_server(monkeypatch, config, kg)
    session_handle = mcp_server._get_collection()
    assert session_handle.get(ids=["seed"]).documents == ["Before reset."]
    assert module._clear_chroma_system_cache()
    session_handle.upsert(ids=["next"], documents=["After reset."], embeddings=[[0.0, 1.0]])
    found = session_handle.get(ids=["seed", "next"])
    assert dict(zip(found.ids, found.documents)) == {
        "seed": "Before reset.",
        "next": "After reset.",
    }
    assert mcp_server._get_collection().count() == 2


def test_read_retry_is_bounded_even_when_both_attempts_reset(held, monkeypatch):
    from chromadb.api.models.Collection import Collection

    _, _, collection = held
    original = Collection.get
    attempts = []

    def always_cut_off(raw, **kwargs):
        attempts.append(1)
        assert module._clear_chroma_system_cache()
        return original(raw, **kwargs)

    monkeypatch.setattr(Collection, "get", always_cut_off)
    with pytest.raises(AttributeError, match="bindings"):
        collection.get(ids=["before"])
    assert attempts == [1, 1]
