"""Identity fencing for held Chroma handles after shared-System resets.

Native replacement and uncertain-write cases derive from independent
cross-review. Small explicit-vector fixtures; no model, private data or service.
"""

from types import SimpleNamespace

import pytest

from mempalace.backends import chroma
from mempalace.backends.base import PalaceRef


@pytest.fixture(params=["backend", "session"])
def identity_handle(tmp_path, monkeypatch, request):
    backend = chroma.ChromaBackend()
    palace = str(tmp_path / "palace")

    def open_collection(create=False):
        return backend.get_collection(
            palace=PalaceRef(id=palace, local_path=palace),
            collection_name="drawers",
            create=create,
            options={"caller_vectors": True},
        )

    original = open_collection(create=True)
    original.add(ids=["shared"], documents=["Original."], embeddings=[[1.0, 0.0]])
    if request.param == "session":
        from mempalace import mcp_server

        monkeypatch.setattr(
            mcp_server, "_config", SimpleNamespace(palace_path=palace, collection_name="drawers")
        )
        monkeypatch.setattr(
            mcp_server, "_client_system_generation", chroma.chroma_system_generation()
        )
        monkeypatch.setattr(mcp_server, "_get_collection", open_collection)
        held = mcp_server._wrap_session_collection(original._collection)
    else:
        held = original
    try:
        yield backend, palace, held, open_collection
    finally:
        backend.close()


def replace_collection(backend, palace, open_collection):
    backend.delete_collection(palace, "drawers")
    replacement = open_collection(create=True)
    replacement.add(ids=["shared"], documents=["Replacement."], embeddings=[[0.0, 1.0]])
    return replacement


def invoke(held, operation):
    if operation == "count":
        return held.count()
    if operation in {"get", "get_filtered"}:
        kwargs = {"where_document": {"$contains": "Replacement"}} if "filtered" in operation else {}
        return held.get(**kwargs)
    if operation in {"query", "query_filtered"}:
        kwargs = {"where_document": {"$contains": "Replacement"}} if "filtered" in operation else {}
        return held.query(query_embeddings=[[0.0, 1.0]], n_results=1, **kwargs)
    if operation == "delete":
        return held.delete(ids=["shared"])
    return getattr(held, operation)(
        ids=["stray" if operation in {"add", "upsert"} else "shared"],
        documents=["Misrouted."],
        embeddings=[[1.0, 1.0]],
    )


@pytest.mark.parametrize(
    "operation",
    [
        "count",
        "get",
        "query",
        "get_filtered",
        "query_filtered",
        "add",
        "upsert",
        "update",
        "delete",
    ],
)
def test_reused_name_never_retargets_held_handle(identity_handle, operation):
    backend, palace, held, open_collection = identity_handle
    original_id = held._collection.id
    replacement = replace_collection(backend, palace, open_collection)
    replacement_id = replacement._collection.id
    assert replacement_id != original_id
    assert chroma._clear_chroma_system_cache()

    # Two refused attempts prove failure does not rebase the held identity.
    for _ in range(2):
        with pytest.raises(RuntimeError, match="collection identity"):
            invoke(held, operation)
        assert held._collection.id == original_id
        assert replacement.get().ids == ["shared"]
        assert replacement.get().documents == ["Replacement."]
        assert replacement._collection.id == replacement_id


def test_read_retry_cannot_cross_identity_change(identity_handle, monkeypatch):
    from chromadb.api.models.Collection import Collection

    backend, palace, held, open_collection = identity_handle
    old_id = held._collection.id
    real_get = Collection.get
    attempts = []

    def replace_during_read(raw, **kwargs):
        attempts.append(str(raw.id))
        if len(attempts) == 1:
            replace_collection(backend, palace, open_collection)
            assert chroma._clear_chroma_system_cache()
            raise RuntimeError("reset interrupted read")
        return real_get(raw, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(Collection, "get", replace_during_read)
        with pytest.raises(RuntimeError, match="collection identity"):
            held.get(ids=["shared"])
    assert attempts == [str(old_id)]
    assert held._collection.id == old_id
    assert open_collection().get().documents == ["Replacement."]


def test_missing_identity_cannot_authorize_reopen():
    generation = chroma.chroma_system_generation()
    raw = SimpleNamespace(count=lambda: pytest.fail("unverified handle dispatched"))
    fresh = chroma.ChromaCollection(raw, generation=generation)
    held = chroma.ChromaCollection(raw, reopen=lambda: fresh, generation=generation - 1)
    with pytest.raises(RuntimeError, match="collection identity"):
        held.count()
    assert held._collection is raw


def test_partial_batch_is_never_replayed_after_multiple_resets(identity_handle, monkeypatch):
    from chromadb.api.models.Collection import Collection

    _, _, held, open_collection = identity_handle
    old_id = held._collection.id
    assert chroma._clear_chroma_system_cache()
    real_add = Collection.add
    attempts = []

    def partial_then_response_lost(raw, **kwargs):
        attempts.append(list(kwargs["ids"]))
        real_add(
            raw,
            **{
                key: value[:1] if isinstance(value, list) else value
                for key, value in kwargs.items()
            },
        )
        assert chroma._clear_chroma_system_cache()
        assert chroma._clear_chroma_system_cache()
        raise TimeoutError("response lost after one row committed")

    with monkeypatch.context() as scoped:
        scoped.setattr(Collection, "add", partial_then_response_lost)
        with pytest.raises(TimeoutError, match="one row committed"):
            held.add(
                ids=["first", "second"],
                documents=["Committed.", "Not committed."],
                embeddings=[[1.0, 1.0], [0.0, 1.0]],
            )
    assert attempts == [["first", "second"]]
    assert set(open_collection().get().ids) == {"shared", "first"}
    assert held.get(ids=["first"]).documents == ["Committed."]
    assert held._collection.id == old_id
