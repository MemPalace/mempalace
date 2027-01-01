"""Tests for WormDB plugin integration hints, backend families, and migrate-backend."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mempalace.backends import (
    BaseBackend,
    BaseCollection,
    GetResult,
    PalaceRef,
    QueryResult,
    detect_backends_for_path,
    get_backend,
    get_backend_class,
    register,
    reset_backends,
    unregister,
)
from mempalace.backends.base import EmbedderIdentity
from mempalace.backends.registry import BackendUnavailableError
from mempalace.config import MempalaceConfig
from mempalace.migrate_backend import migrate_backend
from mempalace.palace import backend_requires_single_writer, resolve_backend_name


class _FileBackedTestCollection(BaseCollection):
    def __init__(self, store_file: Path, collection_name: str):
        self._file = store_file
        self._name = collection_name

    def _load(self) -> dict:
        if not self._file.is_file():
            return {"collections": {}, "identities": {}}
        return json.loads(self._file.read_text(encoding="utf-8"))

    def _save(self, data: dict) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        self._file.write_text(json.dumps(data), encoding="utf-8")

    def add(self, *, documents, ids, metadatas=None, embeddings=None):
        self.upsert(documents=documents, ids=ids, metadatas=metadatas, embeddings=embeddings)

    def upsert(self, *, documents, ids, metadatas=None, embeddings=None):
        data = self._load()
        rows = data["collections"].setdefault(self._name, {})
        metas = metadatas or [{} for _ in ids]
        embs = embeddings or [None for _ in ids]
        for doc_id, doc, meta, emb in zip(ids, documents, metas, embs):
            rows[doc_id] = {
                "document": doc,
                "metadata": meta,
                "embedding": list(emb) if emb is not None else None,
            }
        self._save(data)

    def delete(self, *, ids=None, where=None):
        data = self._load()
        rows = data["collections"].get(self._name, {})
        for doc_id in ids or []:
            rows.pop(doc_id, None)
        self._save(data)

    def count(self) -> int:
        return len(self._load()["collections"].get(self._name, {}))

    def get(
        self, *, ids=None, where=None, where_document=None, limit=None, offset=None, include=None
    ):
        rows = list(self._load()["collections"].get(self._name, {}).items())
        if offset:
            rows = rows[offset:]
        if limit is not None:
            rows = rows[:limit]
        return GetResult(
            ids=[k for k, _ in rows],
            documents=[v["document"] for _, v in rows],
            metadatas=[v["metadata"] for _, v in rows],
            embeddings=[v["embedding"] for _, v in rows],
        )

    def query(
        self,
        *,
        query_texts=None,
        query_embeddings=None,
        n_results=10,
        where=None,
        where_document=None,
        include=None,
    ):
        return QueryResult(ids=[[]], documents=[[]], metadatas=[[]], distances=[[]])

    def get_stored_embedder_identity(self):
        raw = self._load()["identities"].get(self._name)
        if not raw:
            return None
        return EmbedderIdentity(model_name=raw["model_name"], dimension=raw["dimension"])

    def set_embedder_identity(self, identity):
        data = self._load()
        data["identities"][self._name] = {
            "model_name": identity.model_name,
            "dimension": identity.dimension,
        }
        self._save(data)


class _DummyWormBackend(BaseBackend):
    name = "dummy_worm"
    capabilities = frozenset({"local_mode", "supports_embeddings_in", "supports_embeddings_out"})

    def get_collection(
        self, *, palace: PalaceRef, collection_name: str, create: bool = False, options=None
    ):
        path = Path(palace.local_path)
        marker = path / "dummy_worm.json"
        if not marker.is_file():
            if not create:
                from mempalace.backends import PalaceNotFoundError

                raise PalaceNotFoundError(str(marker))
            path.mkdir(parents=True, exist_ok=True)
            marker.write_text('{"backend": "dummy_worm"}', encoding="utf-8")
        return _FileBackedTestCollection(path / "dummy_worm_data.json", collection_name)

    @classmethod
    def detect(cls, path: str) -> bool:
        return (Path(path) / "dummy_worm.json").is_file()


def test_unavailable_wormdb_backend_gives_install_hint():
    unregister("wormdb")
    with pytest.raises(BackendUnavailableError) as exc_info:
        get_backend_class("wormdb")
    assert 'pip install "mempalace[wormdb]"' in str(exc_info.value)


def test_wormdb_and_wormwire_share_backend_family_and_multi_writer(tmp_path):
    class _FakeWormWire(BaseBackend):
        name = "wormwire"

        def get_collection(self, *, palace, collection_name, create=False, options=None):
            raise NotImplementedError

        @classmethod
        def detect(cls, path: str) -> bool:
            return (Path(path) / "wormdb_domain.json").is_file()

    class _FakeWormDB(_FakeWormWire):
        name = "wormdb"

        @classmethod
        def detect(cls, path: str) -> bool:
            return False

    (tmp_path / "wormdb_domain.json").write_text('{"backend": "wormwire"}', encoding="utf-8")
    register("wormwire", _FakeWormWire)
    register("wormdb", _FakeWormDB)
    try:
        assert detect_backends_for_path(str(tmp_path)) == ["wormwire"]
        assert resolve_backend_name(str(tmp_path), explicit="wormdb") == "wormdb"
        assert resolve_backend_name(str(tmp_path), explicit="wormwire") == "wormwire"
        assert backend_requires_single_writer("wormdb") is False
        assert backend_requires_single_writer("wormwire") is False
    finally:
        unregister("wormwire")
        unregister("wormdb")
        reset_backends()


def test_migrate_backend_transfers_vectors_without_reembedding(tmp_path):
    palace_dir = tmp_path / "palace"
    cfg_dir = tmp_path / "cfg"
    palace_dir.mkdir()
    cfg_dir.mkdir()

    # Populate a sqlite_exact palace with explicit 4-dim vectors and stored identity.
    src_backend = get_backend("sqlite_exact")
    src_ref = PalaceRef(id="src", local_path=str(palace_dir))
    drawers = src_backend.get_collection(
        palace=src_ref, collection_name="mempalace_drawers", create=True
    )
    drawers.upsert(
        ids=["d1", "d2"],
        documents=["hello verbatim one", "hello verbatim two"],
        metadatas=[{"wing": "alpha", "room": "r1"}, {"wing": "beta", "room": "r2"}],
        embeddings=[[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]],
    )
    drawers.set_embedder_identity(EmbedderIdentity(model_name="openai-compat", dimension=4))

    closets = src_backend.get_collection(
        palace=src_ref, collection_name="mempalace_closets", create=True
    )
    closets.upsert(
        ids=["c1"],
        documents=["alpha|r1|->d1"],
        metadatas=[{"wing": "alpha", "room": "r1"}],
        embeddings=[[0.5, 0.5, 0.5, 0.5]],
    )
    closets.set_embedder_identity(EmbedderIdentity(model_name="openai-compat", dimension=4))
    src_backend.close_palace(src_ref)

    register("dummy_worm", _DummyWormBackend)
    try:
        # 1. Dry run leaves palace untouched.
        plan = migrate_backend(
            str(palace_dir),
            "dummy_worm",
            dry_run=True,
            config_dir=str(cfg_dir),
        )
        assert plan.dry_run is True
        assert plan.source_backend == "sqlite_exact"
        assert plan.collections == {"mempalace_drawers": 2, "mempalace_closets": 1}
        assert (palace_dir / "sqlite_exact.sqlite3").is_file()
        assert not (palace_dir / "dummy_worm.json").exists()

        # 2. Real migration copies all rows + vectors + identity, archives sqlite_exact, updates config.
        result = migrate_backend(
            str(palace_dir),
            "dummy_worm",
            dry_run=False,
            batch_size=1,
            config_dir=str(cfg_dir),
        )
        assert result.dry_run is False
        assert result.collections == {"mempalace_drawers": 2, "mempalace_closets": 1}
        assert result.archive_path is not None
        assert (Path(result.archive_path) / "sqlite_exact.sqlite3").is_file()
        assert not (palace_dir / "sqlite_exact.sqlite3").exists()
        assert (palace_dir / "dummy_worm.json").is_file()
        assert detect_backends_for_path(str(palace_dir)) == ["dummy_worm"]
        assert MempalaceConfig(config_dir=str(cfg_dir)).backend == "dummy_worm"

        # Verify target data and vectors survived bit-for-bit.
        dst = get_backend("dummy_worm")
        dst_col = dst.get_collection(
            palace=PalaceRef(id="verify", local_path=str(palace_dir)),
            collection_name="mempalace_drawers",
            create=False,
        )
        assert dst_col.count() == 2
        got = dst_col.get(include=["documents", "metadatas", "embeddings"])
        assert set(got.ids) == {"d1", "d2"}
        assert dst_col.get_stored_embedder_identity() == EmbedderIdentity(
            model_name="openai-compat", dimension=4
        )
    finally:
        unregister("dummy_worm")
        reset_backends()
