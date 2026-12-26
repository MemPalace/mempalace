"""Conversation freshness must describe the source bytes actually mined."""

import os
from types import SimpleNamespace

import pytest

from mempalace import convo_miner, normalize as normalize_module
from mempalace._source_state import source_fingerprint
from mempalace.palace import (
    CHUNKER_VERSIONS,
    CONVO_CHUNKER_VERSION,
    NORMALIZE_VERSION,
    MinedSetUnavailable,
    file_already_mined,
    get_collection,
    prefetch_mined_set,
)

_INITIAL = (
    "> What is the plan?\nStart with the schema, then the API.\n\n"
    "> Any risks?\nMigration ordering is the main one.\n"
)
_APPEND = "\n> Did we settle the issue?\nAPPENDED_TURN_MARKER: preserve every live turn.\n"


def _mine(source, palace):
    convo_miner.mine_convos(str(source), str(palace), wing="snapshot")


def _filed_at_current_state(palace, source) -> bool:
    """Whether the transcript reads as filed at the bytes it holds now.

    A re-mine re-stamps only the drawers whose text or filing changed; the
    ones an appended transcript already had keep the state they were filed
    at. The registry row, written last, names the state the whole file was
    filed at, and both mined-set checks must agree on it.
    """
    from mempalace.metadata_types import is_bookkeeping

    current = source_fingerprint(source.stat())
    col = get_collection(str(palace))
    rows = col.get(where={"source_file": str(source)}, include=["metadatas"])
    registry = [
        meta
        for drawer_id, meta in zip(rows["ids"], rows["metadatas"])
        if is_bookkeeping(meta, drawer_id)
    ]
    drawers = [
        meta
        for drawer_id, meta in zip(rows["ids"], rows["metadatas"])
        if not is_bookkeeping(meta, drawer_id)
    ]
    return (
        [meta["source_fingerprint"] for meta in registry] == [current]
        and all(meta.get("source_fingerprint") for meta in drawers)
        and file_already_mined(
            col,
            str(source),
            extract_mode="exchange",
            check_source_fingerprint=True,
            wing="snapshot",
        )
        and prefetch_mined_set(
            col, extract_mode="exchange", source_files=[str(source)], source_fingerprints=True
        ).get(str(source))
        == current
    )


def _documents(palace):
    # Mining may close cached backend handles; reopen after each completed run.
    rows = get_collection(str(palace)).get(include=["documents", "metadatas"])
    print("Stored documents:", rows["documents"])
    print("Stored source mtimes:", [m.get("source_mtime") for m in rows["metadatas"]])
    return rows["documents"]


@pytest.mark.parametrize("initial", [_INITIAL, "hi", ""], ids=["drawers", "short", "empty"])
def test_append_after_read_is_recovered_on_next_mine(tmp_path, monkeypatch, initial):
    source = tmp_path / "session.txt"
    source.write_text(initial, encoding="utf-8")
    original_stat = source.stat()
    palace = tmp_path / "palace"
    original_normalize = convo_miner.normalize_conversations_with_mtime
    appended = False

    def normalize_then_append(filepath, *args, **kwargs):
        nonlocal appended
        result = original_normalize(filepath, *args, **kwargs)
        with source.open("a", encoding="utf-8") as stream:
            stream.write(_APPEND)
        os.utime(
            source,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 60_000_000_000),
        )
        appended = True
        return result

    with monkeypatch.context() as race:
        race.setattr(convo_miner, "normalize_conversations_with_mtime", normalize_then_append)
        _mine(source, palace)

    assert appended, "the source append was not interleaved after normalization"
    print("Source after append:", source.read_text(encoding="utf-8"))
    _documents(palace)
    _mine(source, palace)
    assert any("APPENDED_TURN_MARKER" in doc for doc in _documents(palace)), (
        "A stable re-mine skipped the appended turn after an older read was filed"
    )


def test_append_between_runs_with_submillisecond_mtime_is_recovered(tmp_path):
    """This is a completed-run freshness error, with no concurrent read/write."""
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    original_stat = source.stat()

    with source.open("a", encoding="utf-8") as stream:
        stream.write(_APPEND)
    os.utime(
        source,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 100_000),
    )
    changed_stat = source.stat()
    delta_ns = changed_stat.st_mtime_ns - original_stat.st_mtime_ns
    if not 0 < delta_ns < 1_000_000:
        pytest.skip("the filesystem cannot preserve a submillisecond mtime change")
    assert changed_stat.st_size > original_stat.st_size
    print("Actual mtime delta (ns):", delta_ns)
    print("Source after append:", source.read_text(encoding="utf-8"))

    _mine(source, palace)
    assert any("APPENDED_TURN_MARKER" in doc for doc in _documents(palace)), (
        "A real submillisecond mtime change was treated as an unchanged transcript"
    )


def test_change_during_read_is_recovered_on_next_stable_mine(tmp_path, monkeypatch):
    source = tmp_path / "session.txt"
    initial = (
        "> Which plan?\nDECISION_OLD: keep the implementation small.\n\n"
        "> What is the next step?\nCheck the stored conversation after mining completes.\n"
    )
    source.write_text(initial, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    stored = get_collection(str(palace)).get(include=["documents", "metadatas"])
    before = dict(zip(stored["ids"], zip(stored["documents"], stored["metadatas"])))

    # Make a new generation eligible for mining before interrupting its read.
    pending = initial.replace(
        "Check the stored conversation", "REVIEW_PENDING: inspect the conversation"
    )
    revised = pending.replace("DECISION_OLD", "DECISION_NEW")
    source.write_text(pending, encoding="utf-8")
    original_stat = source.stat()
    original_fdopen = normalize_module.os.fdopen
    changed = False

    class ChangingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, size=-1):
            nonlocal changed
            if changed:
                return self.stream.read(size)
            prefix = self.stream.read(32)
            assert b"DECISION_OLD" in prefix
            # Rewrite bytes the reader has already consumed, before it reads
            # the rest. Both reads and the intervening write use the real file.
            source.write_text(revised, encoding="utf-8")
            os.utime(
                source,
                ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 60_000_000_000),
            )
            changed = True
            return prefix + self.stream.read(-1 if size < 0 else max(0, size - len(prefix)))

    def changing_fdopen(fd, *args, **kwargs):
        file_stat = os.fstat(fd)
        stream = original_fdopen(fd, *args, **kwargs)
        if (file_stat.st_dev, file_stat.st_ino) == (
            original_stat.st_dev,
            original_stat.st_ino,
        ):
            return ChangingReader(stream)
        return stream

    with monkeypatch.context() as race:
        race.setattr(normalize_module.os, "fdopen", changing_fdopen)
        _mine(source, palace)

    assert changed, "the source rewrite was not interleaved during the read"
    assert source.read_text(encoding="utf-8") == revised
    print("Source after rewrite:", revised)
    stored = get_collection(str(palace)).get(include=["documents", "metadatas"])
    after = dict(zip(stored["ids"], zip(stored["documents"], stored["metadatas"])))
    assert after == before, (
        "an unstable read must preserve prior drawers and add no registry sentinel"
    )
    _mine(source, palace)
    assert any("DECISION_NEW" in doc for doc in _documents(palace)), (
        "A changed-during-read transcript was marked current and skipped on retry"
    )


def test_atomic_replacement_with_same_size_and_mtime_is_remined(tmp_path):
    """File freshness can change while sync's source directory stays the same."""
    source = tmp_path / "session.txt"
    initial = _INITIAL + "\n> Shipping plan?\nOLD_REPLACE_MARKER: keep transport local.\n"
    revised = initial.replace("OLD_REPLACE_MARKER", "NEW_REPLACE_MARKER")
    source.write_text(initial, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    original_stat = source.stat()
    original_rows = get_collection(str(palace)).get(
        where={"source_file": str(source)}, include=["metadatas"]
    )
    assert original_rows["ids"]
    original_fingerprints = {m["source_fingerprint"] for m in original_rows["metadatas"]}
    directory_inode = source.parent.stat().st_ino
    directory_identity = str(directory_inode) if directory_inode else None
    assert all(m.get("source_dir_ino") == directory_identity for m in original_rows["metadatas"])

    replacement = tmp_path / "replacement.txt"
    replacement.write_text(revised, encoding="utf-8")
    os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    os.replace(replacement, source)
    replaced_stat = source.stat()
    if not replaced_stat.st_ino or (replaced_stat.st_dev, replaced_stat.st_ino) == (
        original_stat.st_dev,
        original_stat.st_ino,
    ):
        pytest.skip("the filesystem does not expose distinct replacement inodes")
    assert replaced_stat.st_size == original_stat.st_size
    assert replaced_stat.st_mtime_ns == original_stat.st_mtime_ns

    _mine(source, palace)
    docs = _documents(palace)
    assert any("NEW_REPLACE_MARKER" in doc for doc in docs)
    assert not any("OLD_REPLACE_MARKER" in doc for doc in docs)
    replaced_rows = get_collection(str(palace)).get(
        where={"source_file": str(source)}, include=["documents", "metadatas"]
    )
    assert replaced_rows["ids"]
    assert all(m.get("source_dir_ino") == directory_identity for m in replaced_rows["metadatas"])
    # The replaced exchange is re-stamped; the file is filed at its new state.
    replaced = [
        m
        for m, doc in zip(replaced_rows["metadatas"], replaced_rows["documents"])
        if "NEW_REPLACE_MARKER" in doc
    ]
    assert replaced
    assert all(m["source_fingerprint"] not in original_fingerprints for m in replaced)
    assert _filed_at_current_state(palace, source)


@pytest.mark.parametrize("rewrite", [False, True], ids=["unchanged", "same-size-rewrite"])
def test_legacy_mtime_only_rows_upgrade_once_then_skip(tmp_path, monkeypatch, rewrite):
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    collection = get_collection(str(palace))
    rows = collection.get(include=["metadatas"])
    assert rows["ids"]
    collection.update(
        ids=rows["ids"],
        metadatas=[{"source_fingerprint": None} for _ in rows["ids"]],
    )
    legacy_rows = collection.get(include=["metadatas"])
    assert all("source_fingerprint" not in meta for meta in legacy_rows["metadatas"])
    assert all("source_mtime" in meta for meta in legacy_rows["metadatas"])
    if rewrite:
        before = source.stat()
        source.write_text(_INITIAL.replace("schema", "design"), encoding="utf-8")
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert source.stat().st_size == before.st_size

    original_normalize = convo_miner.normalize_conversations_with_mtime
    normalizations = 0

    def counted_normalize(*args, **kwargs):
        nonlocal normalizations
        normalizations += 1
        return original_normalize(*args, **kwargs)

    monkeypatch.setattr(convo_miner, "normalize_conversations_with_mtime", counted_normalize)
    _mine(source, palace)
    assert normalizations == 1, "legacy mtime-only rows must be verified once"
    upgraded = get_collection(str(palace)).get(include=["metadatas"])
    assert all(meta.get("source_fingerprint") for meta in upgraded["metadatas"])
    if rewrite:
        assert any("design" in doc for doc in _documents(palace))

    _mine(source, palace)
    assert normalizations == 1, "an unchanged verified source should skip subsequent normalization"


@pytest.mark.parametrize("rewrite", [False, True], ids=["unchanged", "edited"])
def test_legacy_upgrade_in_another_wing_keeps_original_drawers(tmp_path, monkeypatch, rewrite):
    from mempalace.revisions import load_drawer_revisions

    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    convo_miner.mine_convos(str(source), str(palace), wing="alpha")
    collection = get_collection(str(palace))
    rows = collection.get(include=["metadatas"])
    collection.update(
        ids=rows["ids"], metadatas=[{"source_fingerprint": None} for _ in rows["ids"]]
    )
    before = collection.get(where={"wing": "alpha"}, include=["documents", "metadatas"])
    assert before["ids"]
    if rewrite:
        source.write_text(_INITIAL + _APPEND, encoding="utf-8")

    convo_miner.mine_convos(str(source), str(palace), wing="beta")
    collection = get_collection(str(palace))
    after = collection.get(where={"wing": "alpha"}, include=["documents", "metadatas"])
    assert after == before, "migration must retain active drawers in the original wing"
    beta = collection.get(where={"wing": "beta"}, include=["documents", "metadatas"])
    assert beta["ids"]
    assert all(meta.get("source_fingerprint") for meta in beta["metadatas"])
    assert load_drawer_revisions(str(palace)) == []

    with monkeypatch.context() as unchanged:

        def unexpected_read(*args, **kwargs):
            pytest.fail("legacy drawers in alpha must not trigger another beta re-mine")

        unchanged.setattr(convo_miner, "normalize_conversations_with_mtime", unexpected_read)
        convo_miner.mine_convos(str(source), str(palace), wing="beta")

    # A later shrinking re-mine still prunes beta's stale chunks and journals
    # its prior text, without touching alpha's active memory.
    source.write_text(
        "> Which plan?\nA shorter replacement answer with enough text to keep.\n",
        encoding="utf-8",
    )
    convo_miner.mine_convos(str(source), str(palace), wing="beta")
    collection = get_collection(str(palace))
    assert collection.get(where={"wing": "alpha"}, include=["documents", "metadatas"]) == before
    beta_after = collection.get(where={"wing": "beta"}, include=["documents", "metadatas"])
    beta_texts = [doc for doc in beta_after["documents"] if not doc.startswith("[registry]")]
    assert len(beta_texts) == 1
    assert "shorter replacement" in beta_texts[0]
    journal = load_drawer_revisions(str(palace))
    assert {row["drawer_id"] for row in journal} == {
        drawer_id for drawer_id in beta["ids"] if not drawer_id.startswith("_reg_")
    }
    assert all(row["metadata"]["wing"] == "beta" for row in journal)


@pytest.mark.parametrize("scan", ["scoped", "fast", "paged"])
@pytest.mark.parametrize("mode", ["exchange", "general"])
def test_other_wings_cannot_complete_a_partial_snapshot(
    collection, tmp_path, monkeypatch, scan, mode
):
    from mempalace import palace

    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    fingerprint = source_fingerprint(source.stat())
    key, version = CHUNKER_VERSIONS[mode]
    common = {
        "source_file": str(source),
        "source_fingerprint": fingerprint,
        "normalize_version": NORMALIZE_VERSION,
        "extract_mode": mode,
        key: version,
        "chunk_total": 2,
    }
    collection.add(
        ids=["alpha-0", "alpha-1", "beta-0"],
        documents=["stored conversation"] * 3,
        metadatas=[{**common, "wing": wing} for wing in ["alpha", "alpha", "beta"]],
    )
    if scan == "paged":
        monkeypatch.setattr(palace, "_fast_collection_metadata", lambda *a, **kw: None)

    def prefetched():
        return prefetch_mined_set(
            collection,
            extract_mode=mode,
            source_files=[str(source)] if scan == "scoped" else None,
            source_fingerprints=True,
            wing="beta",
        )

    def complete():
        return file_already_mined(
            collection, str(source), extract_mode=mode, check_source_fingerprint=True, wing="beta"
        )

    assert prefetched() == {}
    assert not complete()
    collection.add(
        ids=["beta-1"],
        documents=["last conversation chunk"],
        metadatas=[{**common, "wing": "beta"}],
    )
    assert prefetched() == {str(source): fingerprint}
    assert complete()


def test_scoped_prefetch_preserves_fingerprints_and_legacy_metadata(collection, tmp_path):
    source = tmp_path / "verified.txt"
    legacy = tmp_path / "legacy.txt"
    source.write_text("verified conversation", encoding="utf-8")
    legacy.write_text("legacy conversation", encoding="utf-8")
    # Keep legacy float metadata exactly representable through the backend.
    os.utime(source, (1_700_000_000, 1_700_000_000))
    os.utime(legacy, (1_700_000_000, 1_700_000_000))
    fingerprint = source_fingerprint(source.stat())
    common = {
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "source_mtime": source.stat().st_mtime,
    }
    collection.add(
        ids=["verified", "legacy", "general", "sweep", "outside"],
        documents=["stored conversation"] * 5,
        metadatas=[
            {
                **common,
                "source_file": str(source),
                "extract_mode": "exchange",
                "source_fingerprint": fingerprint,
            },
            {
                **common,
                "source_file": str(legacy),
                "source_mtime": legacy.stat().st_mtime,
                "ingest_mode": "convos",
            },
            {
                **common,
                "source_file": str(source),
                "extract_mode": "general",
                "source_fingerprint": "other-mode-snapshot",
                CHUNKER_VERSIONS["general"][0]: CHUNKER_VERSIONS["general"][1],
            },
            {**common, "source_file": "sweep.txt", "ingest_mode": "sweep"},
            {**common, "source_file": "outside.txt", "extract_mode": "exchange"},
        ],
    )
    sources = [str(source), str(legacy), "sweep.txt"]

    assert prefetch_mined_set(
        collection, extract_mode="exchange", source_files=sources, source_fingerprints=True
    ) == {str(source): fingerprint, str(legacy): None}
    assert prefetch_mined_set(
        collection, extract_mode="general", source_files=sources, source_fingerprints=True
    ) == {str(source): "other-mode-snapshot"}
    assert prefetch_mined_set(collection, extract_mode="exchange", source_files=sources) == {
        str(source): source.stat().st_mtime,
        str(legacy): legacy.stat().st_mtime,
    }
    assert file_already_mined(
        collection, str(source), extract_mode="exchange", check_source_fingerprint=True
    )
    assert not file_already_mined(
        collection, str(legacy), extract_mode="exchange", check_source_fingerprint=True
    )
    assert not file_already_mined(
        collection, str(source), extract_mode="general", check_source_fingerprint=True
    )
    assert file_already_mined(collection, str(legacy), extract_mode="exchange", check_mtime=True)


def test_fingerprint_recheck_respects_producer_ownership(collection, tmp_path):
    source = tmp_path / "shared.txt"
    source.write_text("verified conversation", encoding="utf-8")
    before = source.stat()
    meta = {
        "source_file": str(source),
        "source_mtime": before.st_mtime,
        "source_fingerprint": source_fingerprint(before),
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "ingest_mode": "convos",
        "extract_mode": "exchange",
    }
    collection.add(ids=["convo"], documents=["verified conversation"], metadatas=[meta])

    # Preserve upstream's positional owner argument as well as the PR's
    # keyword fingerprint check. Another producer cannot prove completion.
    assert file_already_mined(
        collection, str(source), True, "exchange", "convo", check_source_fingerprint=True
    )
    assert not file_already_mined(
        collection, str(source), True, "exchange", "project", check_source_fingerprint=True
    )
    source.write_text("verified conversation with a new turn", encoding="utf-8")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert not file_already_mined(
        collection, str(source), True, "exchange", "convo", check_source_fingerprint=True
    )


def test_scoped_prefetch_keeps_paginated_snapshot_groups_separate(collection, tmp_path):
    source = tmp_path / "session.txt"
    source.write_text("first source snapshot", encoding="utf-8")
    before = source.stat()
    old_fingerprint = source_fingerprint(before)
    source.write_text("first source snapshot, with an appended turn", encoding="utf-8")
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    fingerprint = source_fingerprint(source.stat())
    assert source.stat().st_mtime_ns == before.st_mtime_ns
    assert fingerprint != old_fingerprint

    common = {
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "source_file": str(source),
        "source_mtime": before.st_mtime,
        "extract_mode": "exchange",
        "chunk_total": 1001,
    }
    collection.add(
        ids=[f"chunk-{i}" for i in range(1001)],
        documents=["stored exchange"] * 1001,
        metadatas=[
            {**common, "source_fingerprint": old_fingerprint if i < 500 else fingerprint}
            for i in range(1001)
        ],
    )

    def prefetched():
        return prefetch_mined_set(
            collection,
            extract_mode="exchange",
            source_files=[str(source)],
            source_fingerprints=True,
        )

    assert prefetched() == {}, "partial generations must not combine into a complete source"
    assert not file_already_mined(
        collection, str(source), extract_mode="exchange", check_source_fingerprint=True
    )

    collection.add(
        ids=[f"remaining-{i}" for i in range(500)],
        documents=["recovered exchange"] * 500,
        metadatas=[{**common, "source_fingerprint": fingerprint}] * 500,
    )
    assert prefetched() == {str(source): fingerprint}
    assert file_already_mined(
        collection, str(source), extract_mode="exchange", check_source_fingerprint=True
    )


@pytest.mark.parametrize("source_fingerprints", [False, True], ids=["mtime", "fingerprint"])
def test_scoped_prefetch_retry_does_not_double_count_partial_page(
    collection, tmp_path, source_fingerprints
):
    source = tmp_path / "interrupted.txt"
    source.write_text("source with a partially filed generation", encoding="utf-8")
    # This test checks retry accounting, independent of float round-trip precision.
    os.utime(source, (1_700_000_000, 1_700_000_000))
    fingerprint = source_fingerprint(source.stat())
    common = {
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "extract_mode": "exchange",
        "source_mtime": source.stat().st_mtime,
        "source_fingerprint": fingerprint,
    }
    collection.add(
        ids=[f"partial-{i}" for i in range(1000)] + ["unrelated"],
        documents=["stored exchange"] * 1001,
        metadatas=[{**common, "source_file": str(source), "chunk_total": 1500}] * 1000
        + [{**common, "source_file": "unrelated.txt"}],
    )
    rejected_pages = []

    class RejectSecondScopedPage:
        def count(self):
            return collection.count()

        def get(self, **kwargs):
            where = kwargs.get("where", {})
            if isinstance(where.get("source_file"), dict) and kwargs.get("offset", 0):
                rejected_pages.append(kwargs["offset"])
                raise RuntimeError("scoped pagination temporarily unavailable")
            return collection.get(**kwargs)

    mined = prefetch_mined_set(
        RejectSecondScopedPage(),
        extract_mode="exchange",
        source_files=[str(source)],
        source_fingerprints=source_fingerprints,
    )
    assert rejected_pages, "the failure must occur after a real first scoped page"
    expected = fingerprint if source_fingerprints else source.stat().st_mtime
    assert mined == {"unrelated.txt": expected}, (
        "retrying a full scan must not count the first scoped page twice"
    )
    assert not file_already_mined(
        collection,
        str(source),
        extract_mode="exchange",
        check_mtime=True,
        check_source_fingerprint=source_fingerprints,
    )


_REWRITE_INITIAL = (
    "> Which plan?\nDECISION_OLD: keep the implementation small.\n\n"
    "> What is the next step?\nCheck the stored conversation after mining completes.\n"
)


def _rows(palace):
    rows = get_collection(str(palace)).get(include=["documents", "metadatas"])
    return dict(zip(rows["ids"], zip(rows["documents"], rows["metadatas"])))


@pytest.mark.parametrize("scan", ["full", "over-threshold", "scoped-fallback"])
def test_sqlite_prefetch_preserves_snapshot_groups(tmp_path, monkeypatch, scan):
    from mempalace.backends.chroma import ChromaCollection

    collection = get_collection(str(tmp_path / "palace"))
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    fingerprint = source_fingerprint(source.stat())
    common = {
        "source_file": str(source),
        "source_mtime": 1_700_000_000.0,
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "extract_mode": "exchange",
        "chunk_total": 2,
    }
    collection.add(
        ids=["old-partial", "new-partial", "legacy", "other-mode"],
        documents=["stored exchange"] * 4,
        metadatas=[
            {**common, "source_fingerprint": "old-snapshot"},
            {**common, "source_fingerprint": fingerprint},
            {**common, "source_file": "legacy.txt", "chunk_total": 1},
            {
                **common,
                "extract_mode": "general",
                "source_fingerprint": fingerprint,
                "chunk_total": 1,
            },
        ],
    )
    calls = []
    original_iter = ChromaCollection.iter_metadata

    def counted_iter(self, *args, **kwargs):
        calls.append(True)
        return original_iter(self, *args, **kwargs)

    def no_paging(*args, **kwargs):
        raise RuntimeError("collection paging unavailable")

    monkeypatch.setattr(ChromaCollection, "iter_metadata", counted_iter)
    monkeypatch.setattr(ChromaCollection, "get", no_paging)
    monkeypatch.setattr(ChromaCollection, "count", no_paging)
    sources = {
        "full": None,
        "over-threshold": [str(source)] + [f"candidate-{i}" for i in range(50)],
        "scoped-fallback": [str(source)],
    }[scan]

    def prefetched():
        return prefetch_mined_set(
            collection, extract_mode="exchange", source_files=sources, source_fingerprints=True
        )

    assert prefetched() == {"legacy.txt": None}, "incomplete snapshots must stay separate"
    collection.add(
        ids=["new-complete"],
        documents=["remaining exchange"],
        metadatas=[{**common, "source_fingerprint": fingerprint}],
    )
    assert prefetched() == {"legacy.txt": None, str(source): fingerprint}
    assert len(calls) == 2, "both prefetches must exercise the SQLite metadata stream"


def test_large_sweep_skips_verified_sources_and_recovers_one_append(tmp_path, monkeypatch):
    source_dir = tmp_path / "sessions"
    source_dir.mkdir()
    sources = [source_dir / f"session-{i}.txt" for i in range(51)]
    for i, source in enumerate(sources):
        source.write_text(f"Session {i}\n\n{_INITIAL}", encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source_dir, palace)
    before = _rows(palace)
    normalized = []
    original_normalize = convo_miner.normalize_conversations_with_mtime

    def counted_normalize(filepath, **kwargs):
        normalized.append(filepath)
        return original_normalize(filepath, **kwargs)

    monkeypatch.setattr(convo_miner, "normalize_conversations_with_mtime", counted_normalize)
    _mine(source_dir, palace)
    assert normalized == [], "an unchanged bulk sweep must not re-normalize verified files"
    assert _rows(palace) == before

    changed = sources[0]
    previous_stat = changed.stat()
    with changed.open("a", encoding="utf-8") as stream:
        stream.write(_APPEND)
    os.utime(changed, ns=(previous_stat.st_atime_ns, previous_stat.st_mtime_ns))
    _mine(source_dir, palace)
    assert normalized == [str(changed)]
    after = _rows(palace)
    assert any("APPENDED_TURN_MARKER" in document for document, _ in after.values())
    assert {key: row for key, row in after.items() if row[1]["source_file"] != str(changed)} == {
        key: row for key, row in before.items() if row[1]["source_file"] != str(changed)
    }


@pytest.mark.parametrize("failure", ["read", "post-read-stat"])
def test_io_failure_during_read_preserves_stored_snapshot(tmp_path, monkeypatch, failure):
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    before = _rows(palace)
    source.write_text(_INITIAL + _APPEND, encoding="utf-8")
    original_fdopen = normalize_module.os.fdopen
    source_stat = source.stat()
    failed = []

    class FailingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def read(self, size=-1):
            if failure == "read":
                failed.append(True)
                raise OSError("injected transcript read failure")
            return self.stream.read(size)

        def fileno(self):
            failed.append(True)
            raise OSError("injected post-read stat failure")

    def failing_fdopen(fd, *args, **kwargs):
        file_stat = os.fstat(fd)
        stream = original_fdopen(fd, *args, **kwargs)
        if (file_stat.st_dev, file_stat.st_ino) == (source_stat.st_dev, source_stat.st_ino):
            return FailingReader(stream)
        return stream

    with monkeypatch.context() as race:
        race.setattr(normalize_module.os, "fdopen", failing_fdopen)
        _mine(source, palace)

    assert failed
    assert _rows(palace) == before, "a failed read must not add an unverified registry sentinel"
    _mine(source, palace)
    assert any("APPENDED_TURN_MARKER" in document for document, _ in _rows(palace).values())


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX change-time semantics")
def test_inplace_rewrite_with_same_size_and_restored_mtime_is_remined(tmp_path, monkeypatch):
    source = tmp_path / "session.txt"
    source.write_text(_REWRITE_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    original_stat = source.stat()

    revised = _REWRITE_INITIAL.replace("DECISION_OLD", "DECISION_NEW")
    source.write_text(revised, encoding="utf-8")
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    changed_stat = source.stat()
    assert changed_stat.st_dev == original_stat.st_dev
    assert changed_stat.st_ino == original_stat.st_ino
    assert changed_stat.st_size == original_stat.st_size
    assert changed_stat.st_mtime_ns == original_stat.st_mtime_ns
    if changed_stat.st_ctime_ns == original_stat.st_ctime_ns:
        pytest.skip("the filesystem does not expose a distinct inode change time")

    _mine(source, palace)
    docs = [document for document, _ in _rows(palace).values()]
    assert any("DECISION_NEW" in doc for doc in docs), (
        "a same-size rewrite with restored mtime was skipped despite changed source bytes"
    )
    assert not any("DECISION_OLD" in doc for doc in docs)

    # Reading alone must not change freshness or force another normalization.
    source.read_text(encoding="utf-8")

    def unexpected_normalization(*args, **kwargs):
        pytest.fail("a stable source was normalized again after a read-only access")

    monkeypatch.setattr(convo_miner, "normalize_conversations_with_mtime", unexpected_normalization)
    _mine(source, palace)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX change-time semantics")
def test_restored_mtime_rewrite_during_read_preserves_prior_drawers(tmp_path, monkeypatch):
    source = tmp_path / "session.txt"
    source.write_text(_REWRITE_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    before = _rows(palace)

    # Make a new generation eligible, then rewrite already-consumed bytes
    # while retaining that generation's inode, length and modification time.
    pending = _REWRITE_INITIAL.replace("stored conversation", "latest conversation")
    revised = pending.replace("DECISION_OLD", "DECISION_NEW")
    source.write_text(pending, encoding="utf-8")
    pending_stat = source.stat()
    os.utime(
        source,
        ns=(pending_stat.st_atime_ns, pending_stat.st_mtime_ns + 60_000_000_000),
    )
    original_stat = source.stat()
    original_fdopen = normalize_module.os.fdopen
    changed = False
    changed_stat = None

    class RewritingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def read(self, size=-1):
            nonlocal changed, changed_stat
            if changed:
                return self.stream.read(size)
            prefix = self.stream.read(32)
            assert b"DECISION_OLD" in prefix
            source.write_text(revised, encoding="utf-8")
            os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            changed_stat = source.stat()
            changed = True
            return prefix + self.stream.read(-1 if size < 0 else max(0, size - len(prefix)))

    def rewriting_fdopen(fd, *args, **kwargs):
        file_stat = os.fstat(fd)
        stream = original_fdopen(fd, *args, **kwargs)
        if (file_stat.st_dev, file_stat.st_ino) == (
            original_stat.st_dev,
            original_stat.st_ino,
        ):
            return RewritingReader(stream)
        return stream

    with monkeypatch.context() as race:
        race.setattr(normalize_module.os, "fdopen", rewriting_fdopen)
        _mine(source, palace)

    assert changed, "the source rewrite was not interleaved during the read"
    assert changed_stat.st_dev == original_stat.st_dev
    assert changed_stat.st_ino == original_stat.st_ino
    assert changed_stat.st_size == original_stat.st_size
    assert changed_stat.st_mtime_ns == original_stat.st_mtime_ns
    if changed_stat.st_ctime_ns == original_stat.st_ctime_ns:
        pytest.skip("the filesystem does not expose a distinct inode change time")
    assert source.read_text(encoding="utf-8") == revised
    assert _rows(palace) == before, (
        "a timestamp-preserving rewrite during the read changed the previously filed snapshot"
    )

    _mine(source, palace)
    docs = [document for document, _ in _rows(palace).values()]
    assert any("DECISION_NEW" in doc for doc in docs)
    assert not any("DECISION_OLD" in doc for doc in docs)


@pytest.mark.parametrize("scoped", [False, True], ids=["full", "scoped"])
@pytest.mark.parametrize("totals", [(1, 3), (3, 1), (1, "bad")])
def test_snapshot_checks_read_all_rows_before_trusting_completion(tmp_path, totals, scoped):
    """Fingerprint grouping must retain upstream's whole-scan completeness rule."""
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    fingerprint = source_fingerprint(source.stat())
    collection = get_collection(str(tmp_path / "palace"))
    common = {
        "source_file": str(source),
        "source_mtime": source.stat().st_mtime,
        "source_fingerprint": fingerprint,
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "extract_mode": "exchange",
    }
    collection.add(
        ids=["first", "second"],
        documents=["first exchange", "second exchange"],
        metadatas=[{**common, "chunk_total": total} for total in totals],
    )
    assert (
        prefetch_mined_set(
            collection,
            extract_mode="exchange",
            source_files=[str(source)] if scoped else None,
            source_fingerprints=True,
        )
        == {}
    )
    assert not file_already_mined(
        collection, str(source), extract_mode="exchange", check_source_fingerprint=True
    )


def test_snapshot_read_failure_aborts_instead_of_returning_a_partial_registry(tmp_path):
    """Even a current first page cannot hide a backend error on a later page."""
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    meta = {
        "source_file": str(source),
        "source_mtime": source.stat().st_mtime,
        "source_fingerprint": source_fingerprint(source.stat()),
        "normalize_version": NORMALIZE_VERSION,
        "convo_chunker_version": CONVO_CHUNKER_VERSION,
        "extract_mode": "exchange",
        "chunk_total": 1,
    }

    class BrokenLaterPage:
        def count(self):
            return 1001

        def get(self, **kwargs):
            if kwargs.get("offset", 0):
                raise RuntimeError("injected later-page backend failure")
            return {"ids": [f"row-{i}" for i in range(1000)], "metadatas": [meta] * 1000}

    with pytest.raises(MinedSetUnavailable):
        file_already_mined(
            BrokenLaterPage(), str(source), extract_mode="exchange", check_source_fingerprint=True
        )
    with pytest.raises(MinedSetUnavailable):
        prefetch_mined_set(BrokenLaterPage(), extract_mode="exchange", source_fingerprints=True)


@pytest.mark.parametrize(
    ("raw_turn", "expected", "encoding"),
    [
        (b"\x93caf\xe9\x94", "“café”", "windows-1252"),
        ("café résumé ".encode() + b"\xff", "café résumé \udcff", "utf-8+surrogateescape"),
    ],
    ids=["cp1252", "utf8-stray-byte"],
)
def test_lossless_decoding_keeps_snapshot_freshness(
    tmp_path, monkeypatch, raw_turn, expected, encoding
):
    """The shared decoder and snapshot check must survive each other's updates."""
    source = tmp_path / "session.txt"
    source.write_bytes(_INITIAL.encode() + b"\n> Original words?\n" + raw_turn + b"\n")
    palace = tmp_path / "palace"
    original_stat = source.stat()
    _mine(source, palace)
    rows = get_collection(str(palace)).get(include=["documents", "metadatas"])
    assert any(expected in doc for doc in rows["documents"])
    assert all(meta["source_encoding"] == encoding for meta in rows["metadatas"])
    assert all(
        meta["source_fingerprint"] == source_fingerprint(original_stat)
        for meta in rows["metadatas"]
    )

    with monkeypatch.context() as unchanged:

        def unexpected_read(*args, **kwargs):
            pytest.fail("an unchanged losslessly decoded source should be skipped")

        unchanged.setattr(convo_miner, "normalize_conversations_with_mtime", unexpected_read)
        _mine(source, palace)

    with source.open("ab") as stream:
        stream.write(_APPEND.encode())
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    _mine(source, palace)
    rows = get_collection(str(palace)).get(include=["documents", "metadatas"])
    assert any("APPENDED_TURN_MARKER" in doc for doc in rows["documents"])
    assert any(expected in doc for doc in rows["documents"])
    assert all(meta["source_encoding"] == encoding for meta in rows["metadatas"])
    assert _filed_at_current_state(palace, source)


@pytest.mark.parametrize("field", ["st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns"])
def test_fingerprint_ignores_device_changes_but_tracks_file_changes(tmp_path, field):
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    before = source.stat()
    fields = {
        name: getattr(before, name)
        for name in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    }
    fields[field] += 1
    after = SimpleNamespace(**fields)
    same = field == "st_dev" or (field == "st_ctime_ns" and os.name != "posix")
    assert (source_fingerprint(before) == source_fingerprint(after)) == same


def test_remount_device_change_does_not_invalidate_stored_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    before = source.stat()
    fingerprint = source_fingerprint(before)
    after = SimpleNamespace(
        **{
            name: getattr(before, name)
            for name in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        }
    )
    after.st_dev += 1
    original_stat = os.stat

    def remounted_stat(path, *args, **kwargs):
        if path == str(source):
            return after
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", remounted_stat)
    assert convo_miner._is_unchanged_since_last_mine(str(source), {str(source): fingerprint})


@pytest.mark.parametrize("already_mined", [False, True], ids=["new", "existing"])
@pytest.mark.parametrize("failure", ["size-limit", "permission"])
def test_failed_source_retries_each_pass_and_recovers_without_source_change(
    tmp_path, monkeypatch, caplog, already_mined, failure
):
    source = tmp_path / "session.txt"
    source.write_text(_INITIAL, encoding="utf-8")
    palace = tmp_path / "palace"
    if already_mined:
        _mine(source, palace)
        source.write_text(_INITIAL + _APPEND, encoding="utf-8")
    before = _rows(palace)
    snapshot = source.stat()
    original_read = normalize_module.read_source_text
    attempts = []

    def failed_read(*args, **kwargs):
        attempts.append(args[0])
        if failure == "permission":
            raise PermissionError("injected read permission failure")
        kwargs["max_bytes"] = 16
        return original_read(*args, **kwargs)

    with monkeypatch.context() as blocked:
        blocked.setattr(normalize_module, "read_source_text", failed_read)
        for _ in range(2):
            caplog.clear()
            _mine(source, palace)
            assert "source remains eligible for retry" in caplog.text
            assert _rows(palace) == before
    assert len(attempts) == 2
    assert source_fingerprint(source.stat()) == source_fingerprint(snapshot)
    _mine(source, palace)
    rows = _rows(palace)
    assert rows
    assert source_fingerprint(source.stat()) == source_fingerprint(snapshot)
    assert _filed_at_current_state(palace, source)
    if already_mined:
        assert any("APPENDED_TURN_MARKER" in doc for doc, _ in rows.values())
    with monkeypatch.context() as unchanged:
        unchanged.setattr(normalize_module, "read_source_text", failed_read)
        _mine(source, palace)
    assert len(attempts) == 2, "the recovered snapshot must skip subsequent reads"


_JSONL = (
    '{"type":"user","message":{"content":"What is the plan?"}}\n'
    '{"type":"assistant","message":{"content":"Start with the schema, then the API."}}\n'
)


def test_streamed_jsonl_skips_unchanged_second_mine(tmp_path, monkeypatch):
    source = tmp_path / "session.jsonl"
    source.write_text(_JSONL, encoding="utf-8")
    palace = tmp_path / "palace"
    _mine(source, palace)
    assert _filed_at_current_state(palace, source)

    def unexpected_read(*args, **kwargs):
        pytest.fail("unchanged JSONL was normalized again")

    monkeypatch.setattr(convo_miner, "normalize_conversations_with_mtime", unexpected_read)
    _mine(source, palace)


@pytest.mark.parametrize("overflow", [False, True], ids=["append", "oversized-line"])
def test_streamed_jsonl_growth_during_read(tmp_path, monkeypatch, overflow):
    from mempalace._source_state import SourceChangedDuringReadError

    source = tmp_path / "session.jsonl"
    source.write_text(_JSONL, encoding="utf-8")
    detect = normalize_module._detect_jsonl_line_parser

    def append_after_detection(lines):
        parser = detect(lines)
        with source.open("ab") as stream:
            stream.write(b"x" * 300000 if overflow else b"{}\n")
        return parser

    monkeypatch.setattr(normalize_module, "_detect_jsonl_line_parser", append_after_detection)
    monkeypatch.setattr(normalize_module, "_MAX_TRANSCRIPT_BYTES", 1000)
    metadata = {}
    error = OSError if overflow else SourceChangedDuringReadError
    with pytest.raises(error, match="too large" if overflow else "Source changed"):
        normalize_module.normalize_conversations_with_mtime(str(source), source_metadata=metadata)
    assert metadata == {}
