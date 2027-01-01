"""Re-mines on a real palace: what each miner leaves behind for one file.

Pins the observable contract the miners share, so the write path under them
can change without changing it: a re-mine replaces the file's drawers in its
own scope, leaves other scopes alone, and a failure part-way never leaves the
file with no drawers at all.
"""

import os

import pytest

from mempalace.palace import MineFileErrors, file_already_mined, get_collection


def _paragraphs(prefix: str, count: int) -> str:
    return "\n\n".join(f"{prefix} paragraph {i}. " + "verbatim words " * 40 for i in range(count))


def _touch(path):
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + 10))


def _rows(palace, source_file):
    got = get_collection(palace).get(
        where={"source_file": str(source_file)}, include=["documents", "metadatas"]
    )
    return list(zip(got["documents"], got["metadatas"]))


class _Project:
    def __init__(self, tmp_path):
        from mempalace import miner

        self.miner = miner
        self.src = (tmp_path / "proj").resolve()
        self.src.mkdir()
        self.doc = self.src / "notes.md"
        self.palace = str(tmp_path / "palace")

    def write(self, text):
        self.doc.write_text(text, encoding="utf-8")

    def mine(self):
        self.miner.mine(str(self.src), self.palace, wing_override="proj", agent="test")

    def rows(self):
        return _rows(self.palace, self.doc)


class _Convo:
    def __init__(self, tmp_path):
        from mempalace import convo_miner

        self.convo_miner = convo_miner
        self.src = (tmp_path / "chats").resolve()
        self.src.mkdir()
        self.doc = self.src / "chat.txt"
        self.palace = str(tmp_path / "palace")

    def write(self, turns):
        body = "\n\n".join(
            f"> question {i} " + "asked " * 30 + "\n" + "answer " * 60 for i in turns
        )
        self.doc.write_text(body + "\n", encoding="utf-8")

    def mine(self, extract_mode="exchange"):
        self.convo_miner.mine_convos(
            str(self.src), self.palace, wing="chats", extract_mode=extract_mode
        )

    def rows(self, extract_mode="exchange"):
        """The transcript's drawers; its registry row holds no text."""
        from mempalace.metadata_types import is_bookkeeping

        return [
            (doc, meta)
            for doc, meta in _rows(self.palace, self.doc)
            if meta.get("extract_mode") == extract_mode and not is_bookkeeping(meta)
        ]


def _fail_upserts(monkeypatch, palace):
    def fail(self, *args, **kwargs):
        raise RuntimeError("killed during the write")

    monkeypatch.setattr(type(get_collection(palace)), "upsert", fail)


def _fail_deletes(monkeypatch, palace):
    def fail(self, *args, **kwargs):
        raise RuntimeError("killed before the stale delete")

    monkeypatch.setattr(type(get_collection(palace)), "delete", fail)


# -- project miner ------------------------------------------------------------


def test_project_remine_of_a_shorter_file_leaves_only_its_new_drawers(tmp_path):
    project = _Project(tmp_path)
    project.write(_paragraphs("long", 8))
    project.mine()
    assert len(project.rows()) > 2

    project.write(_paragraphs("short", 1))
    _touch(project.doc)
    project.mine()

    rows = project.rows()
    assert len(rows) == 1
    assert rows[0][0].startswith("short paragraph 0.")
    assert rows[0][1]["chunk_total"] == 1


def test_project_remine_of_a_longer_file_files_every_chunk(tmp_path):
    project = _Project(tmp_path)
    project.write(_paragraphs("short", 1))
    project.mine()

    project.write(_paragraphs("long", 8))
    _touch(project.doc)
    project.mine()

    rows = project.rows()
    assert len(rows) > 2
    assert all("long paragraph" in doc for doc, _ in rows)
    assert {meta["chunk_total"] for _, meta in rows} == {len(rows)}
    assert file_already_mined(get_collection(project.palace), str(project.doc), check_mtime=True)


def test_project_remine_of_a_file_cut_below_the_minimum_keeps_its_drawers(tmp_path):
    project = _Project(tmp_path)
    project.write(_paragraphs("long", 3))
    project.mine()
    before = sorted(doc for doc, _ in project.rows())

    project.write("tiny")
    _touch(project.doc)
    project.mine()

    assert sorted(doc for doc, _ in project.rows()) == before


@pytest.mark.parametrize(
    "foreign",
    [
        {"ingest_mode": "convos", "extract_mode": "exchange"},
        {"ingest_mode": "sweep"},
        {"source_session": "daily_diary"},
        {"id_recipe": "v3", "added_by": "mcp"},
        {},
    ],
    ids=["conversation", "sweep", "diary", "manual", "unrecognised"],
)
def test_project_remine_keeps_drawers_another_producer_filed_for_the_path(tmp_path, foreign):
    """A path is not an ownership scope: the project miner replaces only its own drawers."""
    project = _Project(tmp_path)
    project.write(_paragraphs("long", 2))
    project.mine()
    get_collection(project.palace).upsert(
        ids=["other_scope", "old_project_chunk"],
        documents=["filed by another producer", "an old project chunk"],
        metadatas=[
            {"source_file": str(project.doc), "wing": "elsewhere", "chunk_index": 0, **foreign},
            {
                "source_file": str(project.doc),
                "wing": "proj",
                "chunk_index": 9,
                "normalize_version": 1,
                "chunk_total": 10,
            },
        ],
    )

    project.write(_paragraphs("new", 2))
    _touch(project.doc)
    project.mine()

    docs = [doc for doc, _ in project.rows()]
    assert "filed by another producer" in docs
    assert "an old project chunk" not in docs
    assert all("new paragraph" in doc for doc in docs if doc != "filed by another producer")


def test_project_failed_write_keeps_the_previous_drawers(tmp_path, monkeypatch):
    project = _Project(tmp_path)
    project.write(_paragraphs("old", 3))
    project.mine()
    before = sorted(doc for doc, _ in project.rows())

    project.write(_paragraphs("new", 3))
    _touch(project.doc)
    _fail_upserts(monkeypatch, project.palace)
    with pytest.raises(RuntimeError, match="killed during the write"):
        project.mine()

    assert sorted(doc for doc, _ in project.rows()) == before


def test_project_failed_stale_delete_keeps_text_and_converges(tmp_path, monkeypatch):
    project = _Project(tmp_path)
    project.write(_paragraphs("old", 3))
    project.mine()

    project.write(_paragraphs("new", 1))
    _touch(project.doc)
    real_delete = type(get_collection(project.palace)).delete
    _fail_deletes(monkeypatch, project.palace)
    with pytest.raises(MineFileErrors):
        project.mine()
    assert project.rows(), "the file was left with no drawers"
    col = get_collection(project.palace)
    assert not file_already_mined(col, str(project.doc), check_mtime=True)

    monkeypatch.setattr(type(col), "delete", real_delete)
    project.mine()
    rows = project.rows()
    assert len(rows) == 1
    assert rows[0][0].startswith("new paragraph 0.")


# -- conversation miner -------------------------------------------------------


def test_convo_remine_of_a_shorter_transcript_leaves_only_its_new_drawers(tmp_path):
    convo = _Convo(tmp_path)
    convo.write(range(6))
    convo.mine()
    assert len(convo.rows()) > 2

    convo.write([0])
    _touch(convo.doc)
    convo.mine()

    rows = convo.rows()
    assert len(rows) == 1
    assert "question 0" in rows[0][0]
    assert rows[0][1]["chunk_total"] == 1


def test_convo_remine_of_a_longer_transcript_files_every_exchange(tmp_path):
    convo = _Convo(tmp_path)
    convo.write([0])
    convo.mine()

    convo.write(range(6))
    _touch(convo.doc)
    convo.mine()

    rows = convo.rows()
    assert len(rows) == 6
    # The first exchange reads the same alone as it does in the longer
    # transcript, so its drawer is settled and keeps the count it was filed with.
    assert sorted(meta["chunk_total"] for _, meta in rows) == [1, 6, 6, 6, 6, 6]
    col = get_collection(convo.palace)
    assert file_already_mined(col, str(convo.doc), check_mtime=True, extract_mode="exchange")


def test_convo_remine_leaves_the_other_extract_mode_alone(tmp_path):
    convo = _Convo(tmp_path)
    convo.write(range(3))
    convo.mine(extract_mode="general")
    general = sorted(doc for doc, _ in convo.rows("general"))
    assert general

    convo.mine()
    convo.write([0])
    _touch(convo.doc)
    convo.mine()

    assert len(convo.rows()) == 1
    assert sorted(doc for doc, _ in convo.rows("general")) == general


def test_convo_failed_write_keeps_the_previous_drawers(tmp_path, monkeypatch):
    convo = _Convo(tmp_path)
    convo.write(range(3))
    convo.mine()
    before = sorted(doc for doc, _ in convo.rows())

    convo.write(range(5))
    _touch(convo.doc)
    _fail_upserts(monkeypatch, convo.palace)
    with pytest.raises(MineFileErrors):
        convo.mine()

    assert sorted(doc for doc, _ in convo.rows()) == before


def test_convo_failed_stale_delete_keeps_text_and_converges(tmp_path, monkeypatch):
    convo = _Convo(tmp_path)
    convo.write(range(4))
    convo.mine()

    convo.write([0])
    _touch(convo.doc)
    real_delete = type(get_collection(convo.palace)).delete
    _fail_deletes(monkeypatch, convo.palace)
    with pytest.raises(MineFileErrors):
        convo.mine()
    assert convo.rows(), "the transcript was left with no drawers"
    col = get_collection(convo.palace)
    assert not file_already_mined(col, str(convo.doc), check_mtime=True, extract_mode="exchange")

    monkeypatch.setattr(type(col), "delete", real_delete)
    convo.mine()
    rows = convo.rows()
    assert len(rows) == 1
    assert "question 0" in rows[0][0]


def _record_writes(monkeypatch, palace):
    """Every drawer id the palace is asked to upsert or update, in order."""
    cls = type(get_collection(palace))
    real_upsert, real_update = cls.upsert, cls.update
    writes = []

    def upsert(self, *args, **kwargs):
        writes.append(("upsert", list(kwargs["ids"])))
        return real_upsert(self, *args, **kwargs)

    def update(self, *args, **kwargs):
        writes.append(("update", list(kwargs["ids"])))
        return real_update(self, *args, **kwargs)

    monkeypatch.setattr(cls, "upsert", upsert)
    monkeypatch.setattr(cls, "update", update)
    return writes


def _mined_at_current_state(convo):
    from mempalace.palace import prefetch_mined_set

    col = get_collection(convo.palace)
    current = file_already_mined(
        col,
        str(convo.doc),
        extract_mode="exchange",
        check_source_fingerprint=True,
        wing="chats",
    )
    from mempalace._source_state import source_fingerprint

    prefetched = prefetch_mined_set(
        col, extract_mode="exchange", source_files=[str(convo.doc)], source_fingerprints=True
    ).get(str(convo.doc))
    return current, prefetched == source_fingerprint(convo.doc.stat())


def test_convo_remine_of_an_appended_transcript_writes_only_its_new_exchanges(
    tmp_path, monkeypatch
):
    """A growing session must not rewrite every exchange it already had.

    The Stop hook re-mines an active transcript after each turn. Writing all
    of its drawers twice per re-mine made the palace's write volume grow with
    the square of the session's length.
    """
    convo = _Convo(tmp_path)
    convo.write(range(4))
    convo.mine()
    before = {doc: meta for doc, meta in convo.rows()}
    assert len(before) == 4

    convo.write(range(6))
    _touch(convo.doc)
    writes = _record_writes(monkeypatch, convo.palace)
    convo.mine()

    rows = convo.rows()
    assert len(rows) == 6
    assert not [kind for kind, _ in writes if kind == "update"], writes
    written = [drawer_id for _, ids in writes for drawer_id in ids]
    assert len([i for i in written if not i.startswith("_reg_")]) == 2, writes
    assert written[-1].startswith("_reg_"), "the completion row is written last"
    # The exchanges the transcript already had keep their filing as it was.
    for doc, meta in rows:
        if doc in before:
            assert meta == before[doc]
    assert _mined_at_current_state(convo) == (True, True)


@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
@pytest.mark.parametrize("field", ["source_mtime", "chunk_total"])
def test_convo_remine_repairs_uncomparable_stamp_once(tmp_path, monkeypatch, field, backend):
    """A bad stored stamp must not keep an unchanged source in a re-mine loop."""
    import mempalace.backends.embedding_wrapper as embedding_wrapper
    from mempalace.revisions import load_drawer_revisions

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend)
    convo = _Convo(tmp_path)
    convo.write(range(3))
    convo.mine()
    col = get_collection(convo.palace)
    got = col.get(where={"source_file": str(convo.doc)}, include=["documents", "metadatas"])
    before = {
        row_id: (doc, meta)
        for row_id, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
        if not row_id.startswith("_reg_")
    }
    damaged_id = next(iter(before))
    col.update(ids=[damaged_id], metadatas=[{field: "not-a-number"}])
    assert _mined_at_current_state(convo) == (False, False)
    writes = _record_writes(monkeypatch, convo.palace)
    embedded = []
    real_embed = embedding_wrapper._embed_texts

    def record_embeddings(texts, **kwargs):
        texts = list(texts)
        embedded.extend(texts)
        return real_embed(texts, **kwargs)

    monkeypatch.setattr(embedding_wrapper, "_embed_texts", record_embeddings)

    convo.mine()

    assert _mined_at_current_state(convo) == (True, True)
    written = [row_id for _, ids in writes for row_id in ids]
    assert [row_id for row_id in written if not row_id.startswith("_reg_")] == [damaged_id]
    after = col.get(ids=list(before), include=["documents", "metadatas"])
    for row_id, doc, meta in zip(after["ids"], after["documents"], after["metadatas"]):
        assert doc == before[row_id][0]
        if row_id == damaged_id:
            assert meta[field] == before[row_id][1][field]
        else:
            assert meta == before[row_id][1]
    assert load_drawer_revisions(convo.palace) == []
    assert embedded == [], "repairing stamps must reuse the unchanged text's vectors"

    writes.clear()
    convo.mine()
    assert writes == [], "a repaired source must skip the next unchanged mine"


def test_convo_remine_whose_last_exchange_changed_room_writes_only_what_changed(
    tmp_path, monkeypatch
):
    """The drawer of a transcript's last exchange is the one a next turn grows.

    When the grown text lands in another room, its drawer id changes and the
    old one goes stale. That must not send the re-mine back to rewriting
    every exchange twice: the one pass removes the stale drawer, journaling
    its text first, before it marks the file complete.
    """
    from mempalace.convo_miner import detect_convo_room
    from mempalace.revisions import load_drawer_revisions

    convo = _Convo(tmp_path)
    convo.write(range(4))
    convo.mine()
    before = {meta["chunk_index"]: (doc, meta) for doc, meta in convo.rows()}
    last_doc, last_meta = before[3]

    grown = " The build crashed, the fix failed and the problem is still broken."
    body = convo.doc.read_text(encoding="utf-8").rstrip("\n") + grown
    body += "".join(f"\n\n> question {i} " + "asked " * 30 + "\n" + "answer " * 60 for i in (4, 5))
    convo.doc.write_text(body + "\n", encoding="utf-8")
    _touch(convo.doc)
    writes = _record_writes(monkeypatch, convo.palace)
    deletes = []
    cls = type(get_collection(convo.palace))
    real_delete = cls.delete

    def delete(self, *args, **kwargs):
        deletes.append(list(kwargs.get("ids") or args[0]))
        return real_delete(self, *args, **kwargs)

    monkeypatch.setattr(cls, "delete", delete)
    convo.mine()

    rows = {meta["chunk_index"]: (doc, meta) for doc, meta in convo.rows()}
    assert sorted(rows) == list(range(6))
    new_doc, new_meta = rows[3]
    assert grown.strip() in new_doc
    assert new_meta["room"] != last_meta["room"] == detect_convo_room(last_doc)
    upserted = [i for kind, ids in writes if kind == "upsert" for i in ids]
    updated = [i for kind, ids in writes if kind == "update" for i in ids]
    changed = [i for i in upserted if not i.startswith("_reg_")]
    assert len(changed) == 3, writes
    # Only the drawers it wrote are settled after the stale one is gone.
    assert sorted(updated) == sorted(changed), writes
    assert upserted[-1].startswith("_reg_"), "the completion row is written last"
    assert len(deletes) == 1 and len(deletes[0]) == 1, deletes
    # The exchanges that did not change keep their filing as it was.
    for index in range(3):
        assert rows[index] == before[index]
    journaled = load_drawer_revisions(convo.palace)
    assert [r["content"] for r in journaled] == [last_doc]
    assert _mined_at_current_state(convo) == (True, True)


def test_convo_remine_killed_before_its_completion_row_is_redone(tmp_path, monkeypatch):
    convo = _Convo(tmp_path)
    convo.write(range(3))
    convo.mine()

    convo.write(range(5))
    _touch(convo.doc)
    cls = type(get_collection(convo.palace))
    real_upsert = cls.upsert

    def killed_at_the_registry(self, *args, **kwargs):
        if any(i.startswith("_reg_") for i in kwargs["ids"]):
            raise RuntimeError("killed before the completion row")
        return real_upsert(self, *args, **kwargs)

    monkeypatch.setattr(cls, "upsert", killed_at_the_registry)
    with pytest.raises(MineFileErrors):
        convo.mine()
    assert len(convo.rows()) == 5
    assert _mined_at_current_state(convo) == (False, False)

    monkeypatch.setattr(cls, "upsert", real_upsert)
    convo.mine()
    assert len(convo.rows()) == 5
    assert _mined_at_current_state(convo) == (True, True)


def test_convo_remine_rewrites_an_exchange_whose_text_changed(tmp_path, monkeypatch):
    convo = _Convo(tmp_path)
    convo.write(range(3))
    convo.mine()

    body = convo.doc.read_text(encoding="utf-8").replace("> question 1 ", "> question one ")
    convo.doc.write_text(body, encoding="utf-8")
    _touch(convo.doc)
    writes = _record_writes(monkeypatch, convo.palace)
    convo.mine()

    written = [i for _, ids in writes for i in ids if not i.startswith("_reg_")]
    assert len(written) == 1, writes
    assert any("question one" in doc for doc, _ in convo.rows())
    assert _mined_at_current_state(convo) == (True, True)


def test_project_remine_drops_metadata_the_new_text_no_longer_earns(tmp_path):
    """Chroma merges upserted metadata; a re-mine must not keep stale keys."""
    project = _Project(tmp_path)
    project.write(("We changed MemoryStack in rag/foo.py via do_thing_now(). " * 3 + "\n") * 4)
    project.mine()
    assert any(meta.get("entities") for _, meta in project.rows())

    project.write(_paragraphs("plain lowercase words only", 1))
    _touch(project.doc)
    project.mine()

    rows = project.rows()
    assert len(rows) == 1
    assert "entities" not in rows[0][1], rows[0][1]


# -- write_file_drawers on each backend ---------------------------------------


def _backend_collection(name, tmp_path):
    """The collection a miner holds: the backend's, behind the embedding wrapper."""
    from mempalace.backends import PalaceRef, get_backend
    from mempalace.backends.embedding_wrapper import EmbeddingCollection

    return EmbeddingCollection(
        get_backend(name).get_collection(
            palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
            collection_name="mempalace_drawers",
            create=True,
        )
    )


def _drawer(meta_extra=None):
    meta = {"source_file": "/src/notes.md", "chunk_index": 0, "wing": "w", "room": "r"}
    meta.update(meta_extra or {})
    return ("drawer_0", "verbatim text", meta)


@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
def test_refiling_a_drawer_removes_keys_its_new_metadata_omits(tmp_path, backend):
    from mempalace.palace import write_file_drawers

    col = _backend_collection(backend, tmp_path)
    extra = {"entities": "Alice;Bob", "transforms": "spellcheck_user", "line_start": 3}
    write_file_drawers(col, "/src/notes.md", [_drawer(extra)])
    write_file_drawers(col, "/src/notes.md", [_drawer()])

    meta = col.get(ids=["drawer_0"], include=["metadatas"])["metadatas"][0]
    assert not set(extra) & set(meta), meta
    assert meta["chunk_total"] == 1


@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
def test_a_file_wide_stamp_a_later_turn_adds_does_not_rewrite_earlier_drawers(
    tmp_path, backend, monkeypatch
):
    """``transforms`` and ``source_encoding`` describe the whole file.

    A transformation a new turn first needs leaves the text of the turns
    before it as it was, so those drawers are not rewritten for it; the
    registry row carries the file's current stamps.
    """
    from mempalace.palace import write_file_drawers

    col = _backend_collection(backend, tmp_path)

    def drawers(count, stamps):
        return [
            (
                f"drawer_{i}",
                f"exchange {i} verbatim",
                {**_drawer()[2], "chunk_index": i, "source_fingerprint": "fp", **stamps},
            )
            for i in range(count)
        ]

    def registry(stamps):
        meta = {
            "source_file": "/src/notes.md",
            "wing": "w",
            "room": "_registry",
            "ingest_mode": "registry",
            "source_fingerprint": "fp",
            **stamps,
        }
        return ("_reg_notes", "[registry] /src/notes.md", meta)

    first = {"transforms": "tool_result_truncate"}
    later = {"transforms": "strip_tool_chrome,tool_result_truncate", "source_encoding": "cp1252"}
    write_file_drawers(col, "/src/notes.md", drawers(2, first), completion=registry(first))

    upserted = []
    real_upsert = col.upsert

    def recording_upsert(*args, **kwargs):
        upserted.extend(kwargs["ids"])
        return real_upsert(*args, **kwargs)

    monkeypatch.setattr(col, "upsert", recording_upsert)
    write_file_drawers(col, "/src/notes.md", drawers(3, later), completion=registry(later))

    assert upserted == ["drawer_2", "_reg_notes"]
    got = col.get(ids=["drawer_0", "_reg_notes"], include=["metadatas"])
    by_id = dict(zip(got["ids"], got["metadatas"]))
    assert by_id["drawer_0"]["transforms"] == "tool_result_truncate"
    assert by_id["_reg_notes"]["transforms"] == later["transforms"]


def test_a_failed_upsert_is_never_treated_as_written(tmp_path):
    from mempalace.palace import write_file_drawers

    col = _backend_collection("chroma", tmp_path)
    write_file_drawers(col, "/src/notes.md", [_drawer()])

    def fail(*args, **kwargs):
        raise ValueError("ID already exists")

    col.upsert = fail
    stale = ("drawer_1", "new text", {**_drawer()[2], "chunk_index": 1})
    with pytest.raises(ValueError, match="already exists"):
        write_file_drawers(col, "/src/notes.md", [stale])
    assert col.get(ids=["drawer_0"], include=["metadatas"])["ids"] == ["drawer_0"]


def test_a_dead_backend_during_the_prune_aborts_instead_of_failing_one_file(tmp_path, monkeypatch):
    from mempalace import palace
    from mempalace.backends import BackendError

    col = _backend_collection("chroma", tmp_path)

    def dead(*args, **kwargs):
        raise BackendError("backend closed")

    monkeypatch.setattr(palace, "_source_file_delete_ids", dead)
    with pytest.raises(BackendError):
        palace.write_file_drawers(col, "/src/notes.md", [_drawer()])


def test_format_emptied_file_sentinel_replaces_drawers_under_the_file_lock(tmp_path, monkeypatch):
    import contextlib

    from mempalace import format_miner

    locked = []

    @contextlib.contextmanager
    def record_lock(source_file):
        locked.append(source_file)
        yield

    calls = []
    monkeypatch.setattr(format_miner, "mine_lock", record_lock)
    monkeypatch.setattr(
        format_miner,
        "write_file_drawers",
        lambda *args, **kwargs: calls.append((list(locked), kwargs["prune"])),
    )

    format_miner._register_file(None, "/src/a.docx", "w", "agent", empty=True)
    format_miner._register_file(None, "/src/b.docx", "w", "agent", empty=False)

    assert calls == [(["/src/a.docx"], True), (["/src/a.docx"], False)]


def test_interrupted_embedding_slice_leaves_file_retryable(tmp_path):
    from mempalace.palace import READER_YIELD_ROWS, mine_yield_hook

    convo = _Convo(tmp_path)
    convo.write(range(READER_YIELD_ROWS + 3))
    calls = 0

    def interrupt():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupted between embedding batches")

    with mine_yield_hook(lambda: False, readers_fn=interrupt), pytest.raises(MineFileErrors):
        convo.mine()
    assert len(convo.rows()) == READER_YIELD_ROWS
    assert _mined_at_current_state(convo) == (False, False)
    convo.mine()
    assert len(convo.rows()) == READER_YIELD_ROWS + 3
    assert _mined_at_current_state(convo) == (True, True)


def test_search_cache_reset_between_embedding_slices(tmp_path, monkeypatch):
    from mempalace import mcp_server as mcp, palace
    from mempalace.config import MempalaceConfig

    convo = _Convo(tmp_path)
    count = palace.READER_YIELD_ROWS * 2 + 3
    convo.write(range(count))
    monkeypatch.setattr(mcp, "_config", MempalaceConfig(palace_path=convo.palace))
    reset = False

    def search_retry():
        nonlocal reset
        if not reset and get_collection(convo.palace).count() == palace.READER_YIELD_ROWS:
            mcp._force_chroma_cache_reset()
            get_collection(convo.palace)
            reset = True
            return True
        return False

    with palace.mine_yield_hook(lambda: False, readers_fn=search_retry):
        convo.mine()
    assert reset
    mcp._force_chroma_cache_reset()
    assert _mined_at_current_state(convo) == (True, True)
    assert len(convo.rows()) == count
    collection = get_collection(convo.palace)
    stored = collection.get(include=["embeddings"])
    assert len(stored["embeddings"]) == count + 1
    assert all(len(vector) for vector in stored["embeddings"])
    # An approximate top-k query need not visit the entire index. Check
    # each exchange against its own document filter after reopening.
    found = set()
    for i in range(count):
        result = collection.query(
            query_texts=[f"question {i}"],
            where_document={"$contains": f"question {i} "},
            n_results=1,
        )
        found.update(result["ids"][0])
    assert len(found) == count
