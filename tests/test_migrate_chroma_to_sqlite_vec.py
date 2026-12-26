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


def test_failed_final_swap_keeps_destination_live(tmp_path, monkeypatch):
    """IRIS n4838 A1: the old trio used to be MOVED to .bak before the final
    os.replace(staging -> destination). A raise on that last step - the exact
    PermissionError class Windows prints when a reader still holds the palace
    open - left the destination path with NO active database. Now the old trio
    is COPIED aside and the destination loses its bytes at no point; on failure
    the run leaves the original destination live, the staging palace intact, and
    no half-made .bak set behind."""
    import os as _os

    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3})
    dst.mkdir(parents=True)
    final_db = dst / "sqlite_vec.sqlite3"
    sentinel = b"ORIGINAL-PALACE-BYTES-DO-NOT-LOSE"
    final_db.write_bytes(sentinel)

    script = _load_script()
    real_replace = _os.replace

    def explode_on_final_swap(a, b, *args, **kwargs):
        if str(b) == str(final_db):
            raise PermissionError("simulated: reader still holds the destination")
        return real_replace(a, b, *args, **kwargs)

    monkeypatch.setattr(script.os, "replace", explode_on_final_swap)
    with pytest.raises(PermissionError):
        script.main(["--chroma-path", str(src), "--vec-path", str(dst)])

    assert final_db.read_bytes() == sentinel, "failed swap destroyed the destination"
    assert not list(dst.glob("sqlite_vec.sqlite3.bak-*")), "failed swap left partial .bak copies"
    # Staging survives for a retry, and a fixed second run migrates cleanly.
    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    staging = Path(SQLiteVecBackend._palace_identity(str(dst) + ".tmp"))
    assert (staging / "sqlite_vec.sqlite3").exists(), "staging was not kept for retry"
    monkeypatch.undo()
    _load_script().main(["--chroma-path", str(src), "--vec-path", str(dst)])
    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        assert col.count() == 3
    finally:
        backend.close()
    assert final_db.read_bytes() != sentinel


def test_dimension_zero_sidecar_falls_back_to_real_embedding(tmp_path, monkeypatch, capsys):
    """IRIS n4838 B2: a source whose sidecar probe FAILED records dimension 0,
    and read_chroma may hand back a first row with NO embedding (the copy loop
    skips None rows only later). The old fallback len(all_embs[0]) then died
    with TypeError at the foot of the migration - after every row had already
    been read. The dim must come from the first REAL embedding instead."""
    from mempalace.backends.base import EmbedderIdentity

    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3})

    script = _load_script()
    monkeypatch.setattr(
        script,
        "_source_identity",
        lambda path, name: EmbedderIdentity(model_name="embeddinggemma", dimension=0),
    )
    real_read = script.read_chroma

    def headless(col, name):
        ids, docs, metas, embs = real_read(col, name)
        embs = list(embs)
        embs[0] = None
        return ids, docs, metas, embs

    monkeypatch.setattr(script, "read_chroma", headless)
    # The row-less-embedding collection is honestly INCOMPLETE (item 4: the
    # destination stays untouched, exit 1) - what B2 pinning means is that the
    # run REACHES that verdict instead of dying with TypeError on all_embs[0].
    with pytest.raises(SystemExit) as caught:
        script.main(["--chroma-path", str(src), "--vec-path", str(dst)])
    assert caught.value.code == 1

    out = capsys.readouterr().out
    assert "embeddinggemma (dim 8)" in out, "dimension 0 sidecar did not fall back to row width"
    assert "MIGRATION INCOMPLETE" in out
    assert not (dst / "sqlite_vec.sqlite3").exists(), "destination written despite incomplete copy"

    # The preserved staging build carries the recorded truth: model + width 8.
    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    staging = Path(SQLiteVecBackend._palace_identity(str(dst) + ".tmp"))
    backend, col = _open_vec_collection(staging, "mempalace_drawers")
    try:
        assert col.count() == 2
        identity = col.get_stored_embedder_identity()
        assert identity is not None
        assert identity.model_name == "embeddinggemma"
        assert identity.dimension == 8, "staged identity kept the zero, not the fallback width"
    finally:
        backend.close()


# ── Round 5: independent review (Claude, 2026-12-26) ─────────────────────


def test_stale_wal_is_displaced_before_swap_and_restored_on_failure(tmp_path, monkeypatch):
    """Finding 2 (blocker): os.replace installed the new database while the
    old -wal was still beside it; the failed removal after the swap was
    silently ignored, so a crash in the gap could let SQLite replay old
    frames into the new database. Sidecars are displaced BEFORE the swap and
    put back if the swap fails."""
    import os as _os

    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3})
    dst.mkdir(parents=True)
    final_db = dst / "sqlite_vec.sqlite3"
    final_db.write_bytes(b"ORIGINAL-BYTES")
    (dst / "sqlite_vec.sqlite3-wal").write_bytes(b"STALE-WAL")
    (dst / "sqlite_vec.sqlite3-shm").write_bytes(b"STALE-SHM")

    script = _load_script()
    real_replace = _os.replace

    def explode(a, b, *args, **kwargs):
        if str(b) == str(final_db):
            raise PermissionError("simulated: reader still holds the destination")
        return real_replace(a, b, *args, **kwargs)

    monkeypatch.setattr(script.os, "replace", explode)
    with pytest.raises(PermissionError):
        script.main(["--chroma-path", str(src), "--vec-path", str(dst)])
    assert (dst / "sqlite_vec.sqlite3-wal").read_bytes() == b"STALE-WAL"
    assert (dst / "sqlite_vec.sqlite3-shm").read_bytes() == b"STALE-SHM"
    assert not list(dst.glob("sqlite_vec.sqlite3.displaced-*"))
    assert not list(dst.glob("sqlite_vec.sqlite3.bak-*"))

    monkeypatch.undo()
    _load_script().main(["--chroma-path", str(src), "--vec-path", str(dst)])
    assert not list(dst.glob("sqlite_vec.sqlite3.displaced-*"))
    assert list(dst.glob("sqlite_vec.sqlite3.bak-*"))
    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        assert col.count() == 3
    finally:
        backend.close()


def test_collection_subset_refuses_existing_destination(tmp_path, capsys):
    """Finding 7: --collection on a destination that already holds a palace
    rebuilt the whole database from that one collection (the others survived
    only in .bak)."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3, "mempalace_closets": 2})
    script = _load_script()
    script.main(["--chroma-path", str(src), "--vec-path", str(dst)])

    with pytest.raises(SystemExit) as caught:
        script.main(
            [
                "--chroma-path",
                str(src),
                "--vec-path",
                str(dst),
                "--collection",
                "mempalace_drawers",
            ]
        )
    assert caught.value.code == 1
    assert "already holds a palace" in capsys.readouterr().out

    from mempalace.backends.sqlite_vec import SQLiteVecBackend

    backend = SQLiteVecBackend()
    try:
        assert sorted(backend.list_collection_names(str(dst))) == [
            "mempalace_closets",
            "mempalace_drawers",
        ]
    finally:
        backend.close()


def test_source_count_is_verified_independently(tmp_path, monkeypatch, capsys):
    """Finding 8: source_total was len(all_ids) itself, so rows lost from the
    source during offset paging still verified as complete."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_chroma_source(src, {"mempalace_drawers": 3})
    script = _load_script()
    real_read = script.read_chroma

    def short(col, name):
        ids, docs, metas, embs = real_read(col, name)
        return ids[:-1], docs[:-1], metas[:-1], list(embs)[:-1]

    monkeypatch.setattr(script, "read_chroma", short)
    with pytest.raises(SystemExit) as caught:
        script.main(["--chroma-path", str(src), "--vec-path", str(dst)])
    assert caught.value.code == 1
    assert "INCOMPLETE" in capsys.readouterr().out
    assert not (dst / "sqlite_vec.sqlite3").exists()


def _build_source_with_zero(chroma_path: Path) -> None:
    client = chromadb.PersistentClient(path=str(chroma_path))
    col = client.get_or_create_collection("mempalace_drawers")
    col.add(
        ids=["a", "zrow", "b"],
        documents=["drawer a", "drawer zero", "drawer b"],
        metadatas=[{"n": 1}, {"n": 2}, {"n": 3}],
        embeddings=[_vec(0.2), [0.0] * DIM, _vec(0.4)],
    )


def test_invalid_source_row_blocks_run_without_allow_invalid(tmp_path, capsys):
    """Claude follow-up 1/2: one zero embedding leaves the run INCOMPLETE, the
    destination untouched, and the refused row named in the report."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    dst.mkdir()
    (dst / "sqlite_vec.sqlite3").write_bytes(b"KEEP-ME-INTACT")
    _build_source_with_zero(src)
    script = _load_script()
    with pytest.raises(SystemExit) as excinfo:
        script.main(["--chroma-path", str(src), "--vec-path", str(dst)])
    assert excinfo.value.code == 1
    out = capsys.readouterr().out
    assert "skipped_invalid=1" in out
    assert "zrow" in out
    assert (dst / "sqlite_vec.sqlite3").read_bytes() == b"KEEP-ME-INTACT"
    assert not list(dst.glob("sqlite_vec.sqlite3.bak-*"))


def test_allow_invalid_imports_the_rest_and_says_partial(tmp_path, capsys):
    """Claude follow-up 1/2: --allow-invalid swaps the destination but the run
    is PARTIAL and names the skipped row - never 'verified complete'."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_source_with_zero(src)
    script = _load_script()
    script.main(["--chroma-path", str(src), "--vec-path", str(dst), "--allow-invalid"])
    out = capsys.readouterr().out
    assert "PARTIAL" in out
    assert "zrow" in out
    assert "NOT fully migrated" in out
    assert "Migration verified complete." not in out
    backend, col = _open_vec_collection(dst, "mempalace_drawers")
    try:
        assert sorted(col.get()["ids"]) == ["a", "b"]
    finally:
        backend.close()


def test_collection_subset_with_allow_invalid_still_says_partial(tmp_path, capsys):
    """Claude nit r6: --collection + --allow-invalid must not print
    'verified complete' when the copied collection skipped invalid rows."""
    src = tmp_path / "chroma"
    dst = tmp_path / "vec"
    _build_source_with_zero(src)
    client = chromadb.PersistentClient(path=str(src))
    other = client.get_or_create_collection("other")
    other.add(ids=["o1"], documents=["doc o1"], metadatas=[{"n": 1}], embeddings=[_vec(0.5)])
    script = _load_script()
    script.main(
        [
            "--chroma-path",
            str(src),
            "--vec-path",
            str(dst),
            "--collection",
            "mempalace_drawers",
            "--allow-invalid",
        ]
    )
    out = capsys.readouterr().out
    assert "[PARTIAL] mempalace_drawers" in out
    assert "Migration finished; palace NOT fully migrated." in out
    assert "verified complete" not in out
