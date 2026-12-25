"""Offline RFC001 protection across process boundaries with real local storage."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_WORKER = r"""
import sys
from mempalace import embedding, palace
from mempalace.backends.base import EmbedderIdentity, EmbedderIdentityMismatchError, PalaceRef
from mempalace.backends.sqlite_exact import SQLiteExactBackend
from mempalace.backends.chroma import ChromaBackend
from mempalace.generic_onnx_embedding import GenericONNXEmbedding

def forbidden(*args, **kwargs):
    raise AssertionError("identity enforcement must precede embedding/model loading")

GenericONNXEmbedding._lazy_load = forbidden
GenericONNXEmbedding._embed = forbidden
path, action, recorded, backend, collection_name = sys.argv[1:]
if action in ("seed", "verify-recorded"):
    backend_class = SQLiteExactBackend if backend == "sqlite_exact" else ChromaBackend
    col = backend_class().get_collection(
        palace=PalaceRef(id=path, local_path=path),
        collection_name=collection_name, create=action == "seed",
    )
    if action == "seed":
        if recorded != "unknown":
            col.set_embedder_identity(EmbedderIdentity(recorded, 384))
        col.add(ids=["a"], documents=["original"], metadatas=[{}], embeddings=[[1.] + [0.] * 383])
    else:
        assert col.get_stored_embedder_identity().model_name == recorded
        assert col.get(ids=["a"]).ids == ["a"]
elif action == "create":
    col = palace.get_collection(path, backend=backend, collection_name=collection_name, create=True)
    assert col.get_stored_embedder_identity().model_name == embedding.current_model_name()
    assert embedding.current_model_name().startswith("generic-onnx:")
    col.add(ids=["a"], documents=["original"], metadatas=[{}], embeddings=[[1.] + [0.] * 383])
elif action == "same":
    for create in (False, True):
        col = palace.get_collection(path, backend=backend, collection_name=collection_name, create=create)
        assert col.get(ids=["a"]).ids == ["a"]
elif action == "record-e5-via-cli":
    from contextlib import redirect_stdout
    from io import StringIO
    from mempalace.cli import main

    sys.argv = ["mempalace", "--palace", path, "palace", "set-embedder", "--model", "e5-small"]
    try:
        main()
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("an ambiguous stored label must require explicit --force")
    sys.argv.append("--force")
    output = StringIO()
    with redirect_stdout(output):
        main()
    assert "MEMPALACE_EMBEDDING_MODEL=e5-small " in output.getvalue()
    assert "MEMPALACE_EMBEDDING_MODEL=generic-onnx:" not in output.getvalue()
else:
    for create in (False, True):
        try:
            col = palace.get_collection(path, backend=backend, collection_name=collection_name, create=create)
        except EmbedderIdentityMismatchError:
            continue
        raise AssertionError(f"unsafe {'write' if create else 'read'} open accepted")
"""


def _worker(
    tmp_path,
    action,
    *,
    repo="acme/a",
    model="generic-onnx",
    recorded="unknown",
    backend="sqlite_exact",
    collection="mempalace_drawers",
):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MEMPALACE_", "MEMPAL_"))
    }
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        MEMPALACE_EMBEDDING_MODEL=model,
        MEMPALACE_EMBEDDING_ONNX_REPO=repo,
        MEMPALACE_BACKEND=backend,
    )
    root = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = str(root)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            _WORKER,
            str(tmp_path / "palace"),
            action,
            recorded,
            backend,
            collection,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
@pytest.mark.parametrize(
    "collection", ["mempalace_drawers", "mempalace_closets", "mempalace_assets", "mempalace_aaak"]
)
def test_generic_same_width_swap_refused_in_new_process(tmp_path, backend, collection):
    _worker(tmp_path, "create", repo="acme/a", backend=backend, collection=collection)
    _worker(tmp_path, "same", repo="acme/a", backend=backend, collection=collection)
    _worker(tmp_path, "refuse", repo="acme/b", backend=backend, collection=collection)


@pytest.mark.parametrize("recorded", ["generic-onnx", "unknown"])
@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
def test_legacy_generic_refused_before_embedding(tmp_path, recorded, backend):
    _worker(tmp_path, "seed", recorded=recorded, backend=backend)
    _worker(tmp_path, "refuse", backend=backend)


@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
def test_legacy_e5_label_refused_as_e5_without_relabelling(tmp_path, backend):
    _worker(tmp_path, "seed", model="e5-small", recorded="e5-small", backend=backend)
    _worker(tmp_path, "refuse", model="e5-small", backend=backend)
    _worker(tmp_path, "same", model="minilm", backend=backend)
    _worker(tmp_path, "verify-recorded", recorded="e5-small", backend=backend)


@pytest.mark.parametrize("backend", ["sqlite_exact", "chroma"])
def test_new_e5_identity_reopens_in_new_process(tmp_path, backend):
    _worker(tmp_path, "create", model="e5-small", backend=backend)
    _worker(tmp_path, "same", model="e5-small", backend=backend)
    _worker(tmp_path, "refuse", model="minilm", backend=backend)


def test_set_embedder_cli_records_e5_digest_and_prints_config_name(tmp_path):
    _worker(tmp_path, "seed", recorded="e5-small")
    _worker(tmp_path, "record-e5-via-cli", model="minilm")
    _worker(tmp_path, "same", model="e5-small")


def test_current_generic_identity_uses_cached_snapshot(monkeypatch):
    from mempalace import embedding

    monkeypatch.setattr(embedding, "_EF_CACHE", {})
    monkeypatch.setenv("MEMPALACE_EMBEDDING_MODEL", "generic-onnx")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_REPO", "acme/a")
    ef = embedding.get_embedding_function(device="cpu")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_ONNX_REPO", "acme/b")
    monkeypatch.setenv("MEMPALACE_EMBEDDING_DEVICE", "cpu")
    assert embedding.current_model_name() == ef.identity
    assert embedding._normalize_stored_model_name(ef.identity) == ef.identity
    e5_identity = embedding.current_model_name("e5-small")
    assert e5_identity.startswith("generic-onnx:")
    assert e5_identity != ef.identity


@pytest.mark.parametrize("failure", ["read", "rows", "record"])
def test_generic_identity_bookkeeping_fails_closed(monkeypatch, failure):
    from unittest.mock import MagicMock

    from mempalace import palace
    from mempalace.backends.base import EmbedderIdentityMismatchError, EmbedderIdentityRecordError

    collection = MagicMock()
    collection.effective_embedder_identity.return_value = None
    collection.get_stored_embedder_identity.return_value = None
    monkeypatch.setattr(
        "mempalace.embedding.current_model_name", lambda: "generic-onnx:" + "a" * 64
    )
    monkeypatch.setattr(palace, "_VALIDATED_IDENTITY", set())
    monkeypatch.setattr(
        palace, "_collection_has_rows", lambda *args: None if failure == "rows" else False
    )
    if failure == "read":
        collection.get_stored_embedder_identity.side_effect = OSError("unreadable")
    if failure == "record":
        collection.set_embedder_identity.side_effect = OSError("unwritable")
    error = EmbedderIdentityRecordError if failure == "record" else EmbedderIdentityMismatchError
    with pytest.raises(error):
        palace._enforce_embedder_identity(collection, "/offline", "mempalace_drawers", create=True)
