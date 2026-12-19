"""A source record vouches only for the drawers it was written for (#3055).

The record lives in ``source_state.sqlite3`` and the drawers in
``chroma.sqlite3``. These tests cover what keeps the two honest with each
other: the drawer text digest a complete record stores, the per-row stamps
a kept drawer gets when they cannot be compared, the stores the readers
open on their own, and the closet rebuild a metadata-only re-file triggers.
"""

import os
import shutil
import sqlite3
from unittest.mock import patch

import pytest

from mempalace import convo_miner
from mempalace.palace import (
    NORMALIZE_VERSION,
    MinedSetUnavailable,
    file_already_mined,
    get_collection,
    prefetch_complete_mtimes,
    prefetch_mined_set,
    write_file_drawers,
)
from mempalace.palace.source_state import (
    DIGEST_BOUND_KEYS,
    SOURCE_STATE_FILENAME,
    TEXT_HASH_KEY,
    DrawerDigest,
    SourceStateStore,
    source_stream,
    text_sha256,
)


def _close_handles(palace):
    from mempalace.repair import _close_chroma_handles

    _close_chroma_handles(palace)


def _documents(palace, source):
    got = get_collection(palace).get(where={"source_file": str(source)}, include=["documents"])
    return " ".join(got["documents"])


# -- the project miner ----------------------------------------------------------


def _write_paragraphs(doc, paragraphs, word="verbatim", gap="\n\n", gap_after=None):
    parts = [f"paragraph {i}. " + f"{word} words " * 40 for i in paragraphs]
    text = parts[0]
    for index, part in enumerate(parts[1:], start=1):
        text += (gap_after[1] if gap_after and index == gap_after[0] else gap) + part
    doc.write_text(text, encoding="utf-8")


def _project(tmp_path, paragraphs=range(3), **kwargs):
    src = (tmp_path / "proj").resolve()
    src.mkdir(exist_ok=True)
    # A filename date, so editing the file does not change ``content_date``.
    doc = src / "2026-01-15-notes.md"
    _write_paragraphs(doc, paragraphs, **kwargs)
    return doc, str(tmp_path / "palace")


def _mine_project(doc, palace):
    from mempalace import miner

    miner.mine(str(doc.parent), palace, wing_override="proj", agent="test")


def _set_mtime(path, stamp):
    os.utime(path, (stamp, stamp))


def test_a_project_file_restored_under_its_record_is_filed_again(tmp_path):
    """Restoring chroma.sqlite3 alone rolls the drawers back under the record.

    The edit keeps the chunk count, so the record's snapshot (the file on
    disk) and drawer count both still match; only the digest of the drawer
    text tells the record it no longer describes what is stored.
    """
    doc, palace = _project(tmp_path)
    _set_mtime(doc, 1_700_000_000)
    _mine_project(doc, palace)
    _close_handles(palace)
    backup = tmp_path / "chroma.sqlite3.backup"
    shutil.copy2(os.path.join(palace, "chroma.sqlite3"), backup)

    _write_paragraphs(doc, range(3), word="revised")
    _set_mtime(doc, 1_700_100_000)
    _mine_project(doc, palace)
    assert "revised" in _documents(palace, doc)

    _close_handles(palace)
    shutil.copy2(backup, os.path.join(palace, "chroma.sqlite3"))
    documents = _documents(palace, doc)
    assert "revised" not in documents and "verbatim" in documents

    store = SourceStateStore(palace)
    collection = get_collection(palace)
    assert not file_already_mined(
        collection, str(doc), check_mtime=True, owner="project", source_state=store
    )
    assert str(doc) not in (
        prefetch_complete_mtimes(collection, [str(doc)], source_state=store) or {}
    )

    _mine_project(doc, palace)
    documents = _documents(palace, doc)
    assert "revised" in documents and "verbatim" not in documents
    assert file_already_mined(
        get_collection(palace), str(doc), check_mtime=True, owner="project", source_state=store
    )


def _convo_text(turns, word):
    return "\n\n".join(
        f"> question {i} " + "asked " * 30 + "\n" + f"{word}{i} " * 60 for i in turns
    )


def test_a_transcript_restored_under_its_record_is_filed_again(tmp_path):
    src = tmp_path / "chats"
    src.mkdir()
    chat = src / "a.txt"
    palace = str(tmp_path / "palace")

    def mine():
        convo_miner.mine_convos(str(src), palace, wing="chats", extract_mode="exchange")

    chat.write_text(_convo_text(range(3), "answer") + "\n", encoding="utf-8")
    _set_mtime(chat, 1_700_000_000)
    mine()
    _close_handles(palace)
    backup = tmp_path / "chroma.sqlite3.backup"
    shutil.copy2(os.path.join(palace, "chroma.sqlite3"), backup)

    chat.write_text(_convo_text(range(3), "reply") + "\n", encoding="utf-8")
    _set_mtime(chat, 1_700_100_000)
    mine()
    assert "reply0" in _documents(palace, chat)

    _close_handles(palace)
    shutil.copy2(backup, os.path.join(palace, "chroma.sqlite3"))
    assert "reply0" not in _documents(palace, chat)

    store = SourceStateStore(palace)
    kwargs = dict(extract_mode="exchange", wing="chats", source_state=store)
    assert not file_already_mined(
        get_collection(palace), str(chat), check_source_fingerprint=True, **kwargs
    )
    assert str(chat) not in prefetch_mined_set(
        get_collection(palace), source_files=[str(chat)], source_fingerprints=True, **kwargs
    )

    mine()
    assert "reply0" in _documents(palace, chat)
    assert file_already_mined(
        get_collection(palace), str(chat), check_source_fingerprint=True, **kwargs
    )


def test_a_legacy_project_palace_is_not_rewritten_to_add_the_hash(tmp_path):
    """Drawers filed before the text hash keep their per-row proof.

    An unchanged file is skipped, as before, so its drawers are not written
    just to carry the hash; they get it when the file is re-filed anyway.
    """
    doc, palace = _project(tmp_path)
    _mine_project(doc, palace)
    collection = get_collection(palace)
    ids = collection.get(where={"source_file": str(doc)})["ids"]
    # As an older binary left them: no hash, no record.
    collection.update(ids=ids, metadatas=[{TEXT_HASH_KEY: None}] * len(ids))
    os.remove(os.path.join(palace, SOURCE_STATE_FILENAME))

    def hashes():
        got = get_collection(palace).get(ids=ids, include=["metadatas"])
        return [meta.get(TEXT_HASH_KEY) for meta in got["metadatas"]]

    assert hashes() == [None] * len(ids)
    assert file_already_mined(collection, str(doc), check_mtime=True, owner="project")
    _mine_project(doc, palace)
    assert hashes() == [None] * len(ids)

    _set_mtime(doc, 1_700_200_000)  # touched: re-filed, text unchanged
    _mine_project(doc, palace)
    got = get_collection(palace).get(ids=ids, include=["documents", "metadatas"])
    assert [meta[TEXT_HASH_KEY] for meta in got["metadatas"]] == [
        text_sha256(document) for document in got["documents"]
    ]
    assert file_already_mined(
        get_collection(palace),
        str(doc),
        check_mtime=True,
        owner="project",
        source_state=SourceStateStore(palace),
    )


# -- the digest -------------------------------------------------------------------


def _drawer(text, chunk_index=0, **meta):
    return {TEXT_HASH_KEY: text_sha256(text), "chunk_index": chunk_index, **meta}


def _digest(*metas):
    digest = DrawerDigest()
    for meta in metas:
        digest.add(meta)
    return digest.value


def test_the_drawer_digest_ignores_order_and_counts_duplicates():
    one, two = _drawer("one"), _drawer("two")

    assert _digest(one, two) == _digest(two, one)
    assert _digest(one, one) != _digest(one)
    assert _digest(one, two) != _digest(one, one)
    assert _digest(one, {TEXT_HASH_KEY: None}) is None
    assert _digest(one, {TEXT_HASH_KEY: "not a hash"}) is None


def test_the_drawer_digest_binds_each_text_to_its_place():
    swapped = _digest(_drawer("b", 0), _drawer("a", 1))
    assert _digest(_drawer("a", 0), _drawer("b", 1)) != swapped
    assert _digest(_drawer("a", 1), _drawer("b", 0)) == swapped
    base = _drawer("a", 0, line_start=1, line_end=4, content_date="2026-01-15")
    for key, value in [
        ("chunk_index", 1),
        ("line_start", 2),
        ("line_end", 5),
        ("content_date", "2026-01-16"),
    ]:
        assert key in DIGEST_BOUND_KEYS
        assert _digest({**base, key: value}) != _digest(base)
    # Keys outside the binding (the per-source stamps) do not change it.
    assert _digest({**base, "source_mtime": 1.0, "chunk_total": 9}) == _digest(base)


def test_every_mined_set_reader_scans_the_keys_the_digest_binds():
    from mempalace.palace import _MINED_SCAN_KEYS, _PROJECT_MINED_KEYS

    for keys in (_MINED_SCAN_KEYS, _PROJECT_MINED_KEYS):
        assert TEXT_HASH_KEY in keys
        assert set(DIGEST_BOUND_KEYS) <= set(keys)


def test_an_older_source_state_table_gets_the_digest_column(tmp_path):
    palace = tmp_path / "palace"
    palace.mkdir()
    path = palace / SOURCE_STATE_FILENAME
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE source_head (source_file TEXT NOT NULL, owner TEXT NOT NULL, "
        "extract_mode TEXT NOT NULL, wing TEXT NOT NULL, state TEXT NOT NULL, "
        "chunk_total INTEGER, source_fingerprint TEXT, source_mtime REAL, "
        "normalize_version INTEGER, chunker_version INTEGER, updated_at TEXT NOT NULL, "
        "PRIMARY KEY (source_file, owner, extract_mode, wing))"
    )
    conn.execute(
        "INSERT INTO source_head VALUES ('/a', 'project', '', '', 'complete', 2, NULL, "
        "1.0, ?, NULL, 'then')",
        (NORMALIZE_VERSION,),
    )
    conn.commit()
    conn.close()

    store = SourceStateStore(str(palace))
    old = source_stream("/a", owner="project")
    # Read before any writer migrates the table: no digest, nothing decides.
    assert store.get(old).drawer_digest is None
    new = source_stream("/b", owner="project")
    store.mark_complete(new, chunk_total=1, drawer_digest="1:ab")
    assert store.get(new).drawer_digest == "1:ab"
    assert store.get(old).drawer_digest is None


# -- F1: a kept drawer with a stamp the checks cannot compare ---------------------


def _corrupt_one_stamp(palace, source, key, value):
    collection = get_collection(palace)
    got = collection.get(where={"source_file": str(source)}, include=["metadatas"])
    ids = [i for i, m in zip(got["ids"], got["metadatas"]) if m.get("ingest_mode") != "registry"]
    collection.update(ids=[ids[0]], metadatas=[{key: value}])
    return ids[0]


@pytest.mark.parametrize("key,value", [("source_mtime", "unknown"), ("chunk_total", "n/a")])
def test_an_unprovable_stamp_on_a_kept_transcript_drawer_is_repaired(tmp_path, key, value):
    src = tmp_path / "chats"
    src.mkdir()
    chat = src / "a.txt"
    chat.write_text(_convo_text(range(4), "answer") + "\n", encoding="utf-8")
    palace = str(tmp_path / "palace")

    def mine():
        convo_miner.mine_convos(str(src), palace, wing="chats", extract_mode="exchange")

    mine()
    store = SourceStateStore(palace)
    kwargs = dict(
        check_mtime=True,
        extract_mode="exchange",
        check_source_fingerprint=True,
        wing="chats",
        source_state=store,
    )
    drawer_id = _corrupt_one_stamp(palace, chat, key, value)
    assert not file_already_mined(get_collection(palace), str(chat), **kwargs)

    mine()
    meta = get_collection(palace).get(ids=[drawer_id], include=["metadatas"])["metadatas"][0]
    assert isinstance(meta[key], (int, float))
    assert file_already_mined(get_collection(palace), str(chat), **kwargs)
    assert str(chat) in prefetch_mined_set(
        get_collection(palace),
        extract_mode="exchange",
        source_files=[str(chat)],
        source_fingerprints=True,
        wing="chats",
        source_state=store,
    )


@pytest.mark.parametrize("key,value", [("source_mtime", "unknown"), ("chunk_total", "n/a")])
def test_an_unprovable_stamp_on_a_kept_project_drawer_is_repaired(tmp_path, key, value):
    doc, palace = _project(tmp_path, range(5))
    _mine_project(doc, palace)
    store = SourceStateStore(palace)
    drawer_id = _corrupt_one_stamp(palace, doc, key, value)
    assert not file_already_mined(
        get_collection(palace), str(doc), check_mtime=True, owner="project", source_state=store
    )

    _mine_project(doc, palace)
    meta = get_collection(palace).get(ids=[drawer_id], include=["metadatas"])["metadatas"][0]
    assert isinstance(meta[key], (int, float))
    assert file_already_mined(
        get_collection(palace), str(doc), check_mtime=True, owner="project", source_state=store
    )
    assert str(doc) in prefetch_complete_mtimes(
        get_collection(palace), [str(doc)], source_state=store
    )


# -- F2: producers that keep no record never open the store -----------------------


def _corrupt_source_state(palace):
    with open(os.path.join(palace, SOURCE_STATE_FILENAME), "wb") as handle:
        handle.write(b"this is not a sqlite database" * 100)


def test_a_damaged_source_state_file_does_not_stop_a_reader_with_no_record(tmp_path):
    palace = str(tmp_path / "palace")
    collection = get_collection(palace)
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"x")
    _corrupt_source_state(palace)

    assert not file_already_mined(collection, str(source), check_mtime=True, extract_mode="format")
    assert not file_already_mined(collection, str(source), check_mtime=True)
    assert prefetch_mined_set(collection, extract_mode="format", source_files=[str(source)]) == {}
    # The producers that keep records still refuse to guess.
    with pytest.raises(MinedSetUnavailable):
        file_already_mined(collection, str(source), check_mtime=True, owner="project")
    with pytest.raises(MinedSetUnavailable):
        file_already_mined(collection, str(source), check_mtime=True, extract_mode="exchange")


def test_a_format_mine_survives_a_damaged_source_state_file(tmp_path):
    from mempalace.format_miner import mine_formats

    source_dir = tmp_path / "docs"
    source_dir.mkdir()
    document = source_dir / "doc.pdf"
    document.write_bytes(b"%PDF-1.4 stub")
    palace = str(tmp_path / "palace")
    text = "extracted text " * 40

    def mine():
        with (
            patch("mempalace.format_miner.scan_formats", return_value=[document]),
            patch("mempalace.format_miner._extract_via_markitdown", return_value=text),
        ):
            return mine_formats(format_dir=str(source_dir), palace_path=palace)

    mine()
    assert "extracted text" in _documents(palace, document)
    _close_handles(palace)
    _corrupt_source_state(palace)
    mine()
    assert "extracted text" in _documents(palace, document)


# -- F3: only the first drawer's date and line range are quoted by closets --------


SOURCE = "/proj/notes.md"


def _project_drawers(line_starts):
    return [
        (
            f"drawer_{i}",
            f"text {i}",
            {
                "wing": "proj",
                "room": "general",
                "source_file": SOURCE,
                "chunk_index": i,
                "normalize_version": NORMALIZE_VERSION,
                "source_mtime": 100.0 + sum(line_starts),
                "content_date": "2026-01-15",
                "line_start": start,
                "line_end": start + 2,
            },
        )
        for i, start in enumerate(line_starts)
    ]


@pytest.mark.parametrize("store", [True, False], ids=["record", "per_row"])
def test_only_the_first_drawers_line_range_rebuilds_closets(tmp_path, store):
    palace = str(tmp_path / "palace")
    calls = []

    def file(line_starts):
        write_file_drawers(
            get_collection(palace),
            SOURCE,
            _project_drawers(line_starts),
            owner="project",
            source_state=SourceStateStore(palace) if store else None,
            before_complete=calls.append,
        )

    file([1, 5, 9])
    assert calls == [3]
    file([1, 7, 11])  # a later drawer moved
    assert calls == [3]
    file([2, 7, 11])  # the first one did
    assert calls == [3, 3]


def test_a_later_drawers_line_shift_keeps_llm_closets(tmp_path, monkeypatch):
    from mempalace.config import MempalaceConfig
    from mempalace.palace import get_closets_collection, upsert_closet_lines

    # No overlap: blank lines between two later chunks move their line
    # ranges and leave every chunk's text as it was.
    monkeypatch.setattr(MempalaceConfig, "chunk_overlap", property(lambda self: 0))
    doc, palace = _project(tmp_path, range(3))
    _mine_project(doc, palace)
    collection = get_collection(palace)

    def drawers():
        got = collection.get(where={"source_file": str(doc)}, include=["documents", "metadatas"])
        return {
            i: (d, m["line_start"])
            for i, d, m in zip(got["ids"], got["documents"], got["metadatas"])
        }

    before = drawers()
    assert len(before) == 3
    closets = get_closets_collection(palace)
    closets.delete(where={"source_file": str(doc)})
    upsert_closet_lines(
        closets,
        "closet_llm_notes",
        ["llm topic|entities|→" + ",".join(sorted(before))],
        {"wing": "proj", "room": "general", "source_file": str(doc), "generated_by": "llm:test"},
    )

    _write_paragraphs(doc, range(3), gap_after=(2, "\n\n\n\n\n"))
    _mine_project(doc, palace)

    after = drawers()
    assert {i: d for i, (d, _) in after.items()} == {i: d for i, (d, _) in before.items()}
    shifted = [i for i in after if after[i][1] != before[i][1]]
    assert shifted and all(before[i][1] > 1 for i in shifted)
    got = closets.get(where={"source_file": str(doc)}, include=["metadatas"])
    assert [m.get("generated_by") for m in got["metadatas"]] == ["llm:test"]


# -- the digest binds each drawer's text to its place -----------------------------


def _restore_chroma(palace, backup):
    _close_handles(palace)
    shutil.copy2(backup, os.path.join(palace, "chroma.sqlite3"))


def _backup_chroma(palace, tmp_path):
    _close_handles(palace)
    backup = tmp_path / "chroma.sqlite3.backup"
    shutil.copy2(os.path.join(palace, "chroma.sqlite3"), backup)
    return backup


def _project_layout(palace, doc):
    got = get_collection(palace).get(
        where={"source_file": str(doc)}, include=["documents", "metadatas"]
    )
    return sorted(
        (m["chunk_index"], m.get("line_start"), m.get("line_end"), d)
        for d, m in zip(got["documents"], got["metadatas"])
    )


def _project_reads_mined(palace, doc):
    store = SourceStateStore(palace)
    collection = get_collection(palace)
    one = file_already_mined(
        collection, str(doc), check_mtime=True, owner="project", source_state=store
    )
    bulk = str(doc) in (prefetch_complete_mtimes(collection, [str(doc)], source_state=store) or {})
    return one, bulk


@pytest.mark.parametrize(
    "edit",
    [
        # The same chunk texts in another order.
        lambda doc: _write_paragraphs(doc, [1, 0, 2]),
        # The same chunk texts at the same indexes, on other lines.
        lambda doc: _write_paragraphs(doc, range(3), gap_after=(1, "\n\n\n\n\n")),
    ],
    ids=["reordered", "moved_lines"],
)
def test_a_record_does_not_vouch_for_drawers_restored_to_other_places(tmp_path, monkeypatch, edit):
    """The digest binds each drawer's text to its chunk index and line range.

    An edit that only moves chunk-aligned text keeps the set of drawer texts.
    Restoring chroma.sqlite3 alone then brings back every text at its old
    place: a digest of the texts alone still matches, and the file would be
    skipped for good with stale chunk indexes, line ranges and closets.
    """
    from mempalace.config import MempalaceConfig

    monkeypatch.setattr(MempalaceConfig, "chunk_overlap", property(lambda self: 0))
    doc, palace = _project(tmp_path, range(3))
    _set_mtime(doc, 1_700_000_000)
    _mine_project(doc, palace)
    before = _project_layout(palace, doc)
    assert len(before) == 3
    backup = _backup_chroma(palace, tmp_path)

    edit(doc)
    _set_mtime(doc, 1_700_100_000)
    _mine_project(doc, palace)
    edited = _project_layout(palace, doc)
    assert edited != before
    assert sorted(d for *_, d in edited) == sorted(d for *_, d in before)
    assert _project_reads_mined(palace, doc) == (True, True)

    _restore_chroma(palace, backup)
    assert _project_layout(palace, doc) == before
    assert _project_reads_mined(palace, doc) == (False, False)

    _mine_project(doc, palace)
    assert _project_layout(palace, doc) == edited
    assert _project_reads_mined(palace, doc) == (True, True)


def test_a_transcript_reordered_then_restored_under_its_record_is_filed_again(tmp_path):
    src = tmp_path / "chats"
    src.mkdir()
    chat = src / "a.txt"
    palace = str(tmp_path / "palace")

    def mine():
        convo_miner.mine_convos(str(src), palace, wing="chats", extract_mode="exchange")

    def layout():
        got = get_collection(palace).get(
            where={"source_file": str(chat)}, include=["documents", "metadatas"]
        )
        return sorted((m["chunk_index"], d) for d, m in zip(got["documents"], got["metadatas"]))

    def reads_mined():
        store = SourceStateStore(palace)
        kwargs = dict(extract_mode="exchange", wing="chats", source_state=store)
        one = file_already_mined(
            get_collection(palace), str(chat), check_source_fingerprint=True, **kwargs
        )
        bulk = str(chat) in prefetch_mined_set(
            get_collection(palace), source_files=[str(chat)], source_fingerprints=True, **kwargs
        )
        return one, bulk

    chat.write_text(_convo_text([0, 1, 2], "answer") + "\n", encoding="utf-8")
    _set_mtime(chat, 1_700_000_000)
    mine()
    before = layout()
    backup = _backup_chroma(palace, tmp_path)

    chat.write_text(_convo_text([1, 0, 2], "answer") + "\n", encoding="utf-8")
    _set_mtime(chat, 1_700_100_000)
    mine()
    edited = layout()
    assert edited != before and sorted(d for _, d in edited) == sorted(d for _, d in before)
    assert reads_mined() == (True, True)

    _restore_chroma(palace, backup)
    assert layout() == before
    assert reads_mined() == (False, False)

    mine()
    assert layout() == edited
    assert reads_mined() == (True, True)
