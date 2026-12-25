"""Regression tests for scripts/migrate-chroma-to-sqlite-vec.py (round 3).

Each test pins one review finding:
- item 1: embedder identity must be COPIED from the source, not invented
  (the old "chromadb-migration" stamp read back as the MiniLM family, and
  EmbeddingGemma is 384-wide like MiniLM so the dimension check stayed silent);
- item 2: the existing destination is never deleted - temp-staging build,
  verified atomic swap, old database preserved as sqlite_vec.sqlite3.bak-<ts>;
- item 3: EVERY source collection is migrated by default, and a restricted
  run names what was not copied instead of claiming completion.
"""

import importlib.util
from pathlib import Path

import pytest

chromadb = pytest.importorskip("chromadb")

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "migrate-chroma-to-sqlite-vec.py"

pytest.importorskip(
    "sqlite_vec",
    reason="sqlite_vec backend tests require the optional sqlite-vec dependency",
)

DIM = 8


def _load_script():
    spec = importlib.util.spec_from_file_location("migrate_chroma_to_sqlite_vec", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _vec(value: float) -> list[float]:
    return [value] * DIM


def _build_chroma_source(chroma_path: Path, collections: dict[str, int]) -> None:
    """Create a chroma palace; collections maps name -> row count.

    Embeddings are passed explicitly so no embedding function ever runs
    (conftest keeps the native ONNX path out of tests).
    """
    client = chromadb.PersistentClient(path=str(chroma_path))
    for name, count in collections.items():
        col = client.get_or_create_collection(name)
        if count == 0:
            continue
        col.add(
            ids=[f"{name}-{i}" for i in range(count)],
            documents=[f"drawer text {name} {i}" for i in range(count)],
            metadatas=[{"wing": name, "n": i} for i in range(count)],
            embeddings=[_vec(0.1 + (i % 5) * 0.15) for i in range(count)],
        )


def _record_identity(chroma_path: Path, collection_name: str, model_name: str) -> None:
    from mempalace.backends._sidecar import EMBEDDER_SIDECAR_FILENAME, write_embedder_sidecar
    from mempalace.backends.base import EmbedderIdentity

    write_embedder_sidecar(
        str(chroma_path / EMBEDDER_SIDECAR_FILENAME),
        collection_name,
        EmbedderIdentity(model_name=model_name, dimension=DIM),
    )


def _open_vec_collection(vec_path: Path, collection_name: str):
    from mempalace.backends.base import PalaceRef
    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    backend = SQLiteVecBackend()
    col = backend.get_collection(
        palace=PalaceRef(id=str(vec_path), local_path=str(vec_path)),
        collection_name=collection_name,
        create=False,
    )
    return backend, col


def test_identity_is_copied_not_invented(tmp_path, capsys):
    """Item 1: a source whose sidecar says embeddinggemma must migrate to a
    destination recording embeddinggemma - never 'chromadb-migration', never
    normalized to the MiniLM family."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 5})
    _record_identity(src, "mempalace_drawers", "embeddinggemma")

    _load_script().main(["--chroma-path", str(src), "--vec-path", str(dst)])

    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        identity = col.get_stored_embedder_identity()
        assert identity is not None
        assert identity.model_name == "embeddinggemma"
        assert col.count() == 5
    finally:
        backend.close()
    out = capsys.readouterr().out
    assert "chromadb-migration" not in out
    assert "Migration verified complete" in out


def test_no_source_identity_records_nothing(tmp_path, capsys):
    """Item 1 boundary: a source palace with no recorded identity must leave
    the destination unknown - a silent 'unknown' beats a stamped lie."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3})

    _load_script().main(["--chroma-path", str(src), "--vec-path", str(dst)])

    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        assert col.get_stored_embedder_identity() is None
        assert col.count() == 3
    finally:
        backend.close()
    assert "no recorded embedder identity" in capsys.readouterr().out


def test_every_collection_is_migrated(tmp_path):
    """Item 3: the default run copies EVERY source collection - the old
    script read only one name and still claimed a complete migration."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 4, "mempalace_closets": 2, "team-42-notes": 3})
    _record_identity(src, "team-42-notes", "embeddinggemma")

    _load_script().main(["--chroma-path", str(src), "--vec-path", str(dst)])

    from mempalace.backends.base import PalaceRef
    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    backend = SQLiteVecBackend()
    try:
        assert backend.list_collection_names(str(dst)) == [
            "mempalace_closets",
            "mempalace_drawers",
            "team-42-notes",
        ]
        for name, want in (
            ("mempalace_drawers", 4),
            ("mempalace_closets", 2),
            ("team-42-notes", 3),
        ):
            col = backend.get_collection(
                palace=PalaceRef(id=str(dst), local_path=str(dst)),
                collection_name=name,
                create=False,
            )
            assert col.count() == want, name
        notes = backend.get_collection(
            palace=PalaceRef(id=str(dst), local_path=str(dst)),
            collection_name="team-42-notes",
            create=False,
        )
        identity = notes.get_stored_embedder_identity()
        assert identity is not None and identity.model_name == "embeddinggemma"
    finally:
        backend.close()


def test_rerun_preserves_previous_destination(tmp_path):
    """Item 2: a rerun converges on the source AND keeps the old database as
    sqlite_vec.sqlite3.bak-<ts> - never a pre-delete. Drawers added to the
    destination after the first run survive in the preserved file."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 5})
    script = _load_script()
    script.main(["--chroma-path", str(src), "--vec-path", str(dst)])

    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    col.add(documents=["post-migration drawer"], ids=["late-1"], embeddings=[_vec(0.42)])
    backend.close()
    original = (dst / "sqlite_vec.sqlite3").read_bytes()

    script.main(["--chroma-path", str(src), "--vec-path", str(dst)])

    baks = list(dst.glob("sqlite_vec.sqlite3.bak-*"))
    assert baks, "the previous destination must be preserved, not deleted"
    assert baks[0].read_bytes() == original

    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        # the live destination converges on the source truth
        assert col.count() == 5
        assert col.get(ids=["late-1"])["ids"] == []
    finally:
        backend.close()


def test_incomplete_run_leaves_destination_untouched(tmp_path, monkeypatch):
    """Item 2 failure path: when verification fails the swap must NOT happen -
    the old destination keeps every byte and no .bak is created."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    dst.mkdir()
    (dst / "sqlite_vec.sqlite3").write_bytes(b"KEEP-ME-INTACT")
    _build_chroma_source(src, {"mempalace_drawers": 2})

    script = _load_script()
    monkeypatch.setattr(
        script,
        "_copy_collection",
        lambda backend, chroma_path, staging_path, name, col: {
            "name": name,
            "source": 2,
            "imported": 1,
            "skipped_no_embedding": 0,
            "failed": 1,
            "backend_count": 1,
            "verified": False,
        },
    )
    with pytest.raises(SystemExit) as excinfo:
        script.main(["--chroma-path", str(src), "--vec-path", str(dst)])
    assert excinfo.value.code == 1
    assert (dst / "sqlite_vec.sqlite3").read_bytes() == b"KEEP-ME-INTACT"
    assert not list(dst.glob("sqlite_vec.sqlite3.bak-*"))


def test_restricted_run_names_the_uncopied(tmp_path, capsys):
    """Item 3 wording: --collection copies its subset and the report names the
    collections NOT copied; 'verified complete' is never printed for a partial."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3, "mempalace_closets": 2})

    _load_script().main(
        ["--chroma-path", str(src), "--vec-path", str(dst), "--collection", "mempalace_drawers"]
    )

    out = capsys.readouterr().out
    assert "NOT copied" in out and "mempalace_closets" in out
    assert "verified complete; palace NOT fully migrated" in out
    assert "Migration verified complete" not in out

    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    backend = SQLiteVecBackend()
    try:
        assert backend.list_collection_names(str(dst)) == ["mempalace_drawers"]
    finally:
        backend.close()


def test_staging_handle_survives_argv_spelling(tmp_path, monkeypatch, capsys):
    """qwen4-max delta round on fc6958e8, MAJOR-2: the backend now keys its
    handle cache by canonical palace identity, and the script's post-import
    FTS rebuild looks that cache up by the STAGING path - a raw argv spelling
    (forward slashes, trailing separator) missed the lookup and the rebuild was
    silently SKIPPED, so the swapped destination lost the contracted pre-swap
    consistency pass. Staging must be built in the same identity the backend
    caches under."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3})

    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    calls: list = []
    original = SQLiteVecBackend._rebuild_fts_rows

    def spy(conn):
        calls.append(conn)
        return original(conn)

    monkeypatch.setattr(SQLiteVecBackend, "_rebuild_fts_rows", staticmethod(spy))

    messy = str(dst).replace("\\", "/") + "/"
    _load_script().main(["--chroma-path", str(src), "--vec-path", messy])

    assert calls, "staged fts rebuild was skipped for a messy --vec-path spelling"
    out = capsys.readouterr().out
    assert "Migration verified complete" in out
    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        assert col.count() == 3
    finally:
        backend.close()
