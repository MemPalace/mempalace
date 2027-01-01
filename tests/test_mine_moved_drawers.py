"""A drawer moved to another wing or room stays there, and mining goes on.

``mempalace_update_drawer``, ``wings split``, ``migrate-wings`` and ``rooms
apply`` change a drawer's ``wing`` or ``room`` and keep its id. The next mine
of the source computes that id again from the place it files to. It used to
stop the whole run with a ``CollisionError`` when the wing differed, and to
undo the move when only the room did.
"""

import os

import pytest

from mempalace.collision_scan import CollisionError
from mempalace.convo_miner import mine_convos
from mempalace.metadata_types import is_bookkeeping
from mempalace.miner import chunk_text, mine
from mempalace.palace import MineFileErrors, get_collection

_mtime = [1_800_000_000]


def _write(path, text):
    """Write ``text`` with an mtime no earlier write of this run had."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _mtime[0] += 10
    os.utime(path, (_mtime[0], _mtime[0]))


def _rows(palace, source=None):
    got = get_collection(palace, create=False).get(include=["documents", "metadatas"])
    return {
        row_id: (doc, meta)
        for row_id, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
        if not is_bookkeeping(meta, row_id)
        and (source is None or meta["source_file"] == str(source.resolve()))
    }


def _place(row):
    return row[1]["wing"], row[1]["room"]


def _find(palace, needle, source=None):
    found = [
        (row_id, *_place(row)) for row_id, row in _rows(palace, source).items() if needle in row[0]
    ]
    assert len(found) == 1, f"{needle!r} is stored in {len(found)} drawers: {found}"
    return found[0]


@pytest.fixture
def move(monkeypatch, config):
    """Move one drawer the way an agent does."""
    from mempalace import mcp_server

    monkeypatch.setattr(mcp_server, "_config", config)

    def update(drawer_id, **where):
        result = mcp_server.tool_update_drawer(drawer_id, **where)
        assert result["success"], result

    return update


# -- project files -------------------------------------------------------------


def _paragraph(name):
    return " ".join(f"{name}{n:03d}" for n in range(75))


def _doc(*names):
    return "\n\n".join(_paragraph(name) for name in names) + "\n"


class Project:
    def __init__(self, root, palace):
        self.root, self.palace = root, palace
        self.doc, self.other = root / "a_notes.md", root / "b_other.md"
        self.wing = "acme-app"
        self.write("alpha", "bravo", "charlie", "delta")
        _write(self.other, _doc("oscar"))
        self.mine()

    def write(self, *names):
        _write(self.doc, _doc(*names))

    def mine(self):
        mine(str(self.root), self.palace, wing_override=self.wing)

    def assert_whole(self):
        """The palace holds the file's text exactly once."""
        chunks = chunk_text(self.doc.read_text(encoding="utf-8"), str(self.doc))
        stored = [doc for doc, _ in _rows(self.palace, self.doc).values()]
        assert sorted(stored) == sorted(chunk["content"] for chunk in chunks)


@pytest.fixture
def project(tmp_path, palace_path):
    return Project(tmp_path / "project", palace_path)


@pytest.mark.parametrize("where", [{"wing": "decisions"}, {"room": "decisions"}])
def test_a_moved_project_drawer_stays_put_through_later_mines(project, move, where):
    drawer_id, wing, room = _find(project.palace, "bravo050")
    move(drawer_id, **where)
    moved_to = (where.get("wing", wing), where.get("room", room))

    project.mine()
    assert _find(project.palace, "bravo050") == (drawer_id, *moved_to)
    project.assert_whole()

    # Growth, with an untouched later file that must be reached too.
    project.write("alpha", "bravo", "charlie", "delta", "echo")
    _write(project.other, _doc("oscar", "papa"))
    project.mine()
    project.assert_whole()
    assert _find(project.palace, "bravo050") == (drawer_id, *moved_to)
    assert _find(project.palace, "echo050")[1:] == (wing, room)
    assert _find(project.palace, "papa050")[1:] == (wing, room)

    # An insertion before the moved text shifts every later chunk by one. The
    # move stays with the text, not with the position the text used to have.
    project.write("alpha", "sierra", "bravo", "charlie", "delta", "echo")
    project.mine()
    project.assert_whole()
    assert _find(project.palace, "sierra050")[1:] == (wing, room)
    in_new_place = [
        doc for doc, meta in _rows(project.palace).values() if _place((doc, meta)) == moved_to
    ]
    assert len(in_new_place) == 1

    # Once filed, nothing is left to do.
    before = _rows(project.palace)
    project.mine()
    assert _rows(project.palace) == before


def test_an_edit_of_the_moved_text_is_filed_where_the_drawer_was_moved(project, move):
    drawer_id, _, room = _find(project.palace, "delta050")
    move(drawer_id, wing="decisions")

    text = project.doc.read_text(encoding="utf-8").replace("delta050", "delta050 corrected")
    _write(project.doc, text)
    project.mine()

    project.assert_whole()
    assert _find(project.palace, "delta050 corrected") == (drawer_id, "decisions", room)


def test_removing_the_moved_text_does_not_move_its_neighbour(project, move):
    move(_find(project.palace, "bravo050")[0], wing="decisions")
    project.write("alpha", "charlie", "delta")
    project.mine()

    project.assert_whole()
    rows = _rows(project.palace, project.doc).values()
    assert {meta["wing"] for _, meta in rows} == {"acme-app"}


HAND_WRITTEN = "Decision: we chose the 4 bar seal because the 3 bar one leaked."


@pytest.mark.parametrize("text", [HAND_WRITTEN, (HAND_WRITTEN + " ") * 40], ids=["short", "long"])
def test_a_drawer_moved_and_rewritten_is_left_alone(project, move, text):
    drawer_id, wing, room = _find(project.palace, "bravo050")
    move(drawer_id, wing="decisions", content=text)

    def mine():
        project.mine()
        rows = _rows(project.palace, project.doc)
        ours = [row for row in rows.values() if row[1]["wing"] == "decisions"]
        ours.sort(key=lambda row: row[1]["chunk_index"])
        assert "".join(doc for doc, _ in ours) == text
        chunks = chunk_text(project.doc.read_text(encoding="utf-8"), str(project.doc))
        assert sorted(doc for doc, meta in rows.values() if meta["wing"] == wing) == sorted(
            chunk["content"] for chunk in chunks
        )
        return rows

    project.write("alpha", "bravo", "charlie", "delta", "echo")
    filed = mine()
    assert mine() == filed
    project.write("alpha", "sierra", "charlie", "delta")
    mine()
    # The original text is filed under an id the hand-written drawer does not answer to.
    from mempalace.mcp_server import tool_get_drawer

    assert tool_get_drawer(drawer_id)["content"] == text


def test_a_small_correction_by_hand_is_not_replaced_by_the_similar_source_text(project, move):
    drawer_id, wing, room = _find(project.palace, "bravo050")
    corrected = _rows(project.palace)[drawer_id][0].replace("bravo050", "bravo-fifty")
    move(drawer_id, wing="decisions", content=corrected)
    project.write("alpha", "bravo", "charlie", "delta", "echo")
    project.mine()
    assert _find(project.palace, "bravo-fifty") == (drawer_id, "decisions", room)
    assert _find(project.palace, "bravo050")[1:] == (wing, room)

    # Once the source says the same, the text is the source's again.
    text = project.doc.read_text(encoding="utf-8").replace("bravo050", "bravo-fifty")
    _write(project.doc, text)
    project.mine()
    project.assert_whole()


def test_text_rewritten_before_rewrites_were_stamped_is_journaled(project):
    """An older version left no sign that the text was not the source's."""
    from mempalace.revisions import load_drawer_revisions

    drawer_id, _, _ = _find(project.palace, "bravo050")
    get_collection(project.palace, create=False).update(
        ids=[drawer_id], documents=[HAND_WRITTEN], metadatas=[{"wing": "decisions"}]
    )
    before = _rows(project.palace, project.doc)
    project.write("alpha", "bravo", "charlie", "delta", "echo")
    project.mine()

    project.assert_whole()
    after = _rows(project.palace, project.doc)
    # Every displaced position, including the hand edit, must survive exactly once.
    expected = sorted(
        (key, doc) for key, (doc, _) in before.items() if key not in after or after[key][0] != doc
    )
    saved = load_drawer_revisions(project.palace)
    assert sorted((row["drawer_id"], row["content"]) for row in saved) == expected
    (revision,) = [row for row in saved if row["drawer_id"] == drawer_id]
    assert (revision["drawer_id"], revision["content"]) == (drawer_id, HAND_WRITTEN)
    assert revision["metadata"]["wing"] == "decisions"


def test_migrate_wings_then_mining_under_the_old_spelling(project):
    """A name such as ``acme-app`` in mempalace.yaml is used as written."""
    from mempalace.migrate import migrate_wing_names

    assert migrate_wing_names(project.palace, confirm=True)
    ids = set(_rows(project.palace))
    project.mine()
    assert set(_rows(project.palace)) == ids

    project.write("alpha", "bravo", "xray", "delta", "echo")
    project.mine()
    project.assert_whole()
    assert _find(project.palace, "bravo050")[1] == "acme_app"

    # Mining under the new spelling takes the leftovers over, once.
    project.wing = "acme_app"
    project.write("alpha", "bravo", "xray", "delta", "echo", "foxtrot")
    project.mine()
    project.assert_whole()
    assert {meta["wing"] for _, meta in _rows(project.palace, project.doc).values()} == {"acme_app"}


def test_a_moved_format_drawer_is_journaled_when_its_file_is_emptied(palace_path, move):
    from mempalace import format_miner
    from mempalace.revisions import load_drawer_revisions

    col = get_collection(palace_path)
    source = "/src/report.docx"
    chunks = [
        {"content": f"Text of section {n} of the report.", "chunk_index": n} for n in range(3)
    ]
    format_miner._file_chunks_locked(
        col, source, chunks, "acme", "documents", "mempalace", palace_path=palace_path
    )
    ids = {n: _find(palace_path, f"section {n} ")[0] for n in range(3)}
    move(ids[1], wing="decisions")
    move(ids[2], wing="decisions", content=HAND_WRITTEN)

    format_miner._register_file(
        col, source, "acme", "mempalace", empty=True, palace_path=palace_path
    )
    assert _find(palace_path, HAND_WRITTEN)[0] == ids[2]
    assert set(_rows(palace_path)) == {ids[2]}
    revisions = load_drawer_revisions(palace_path, ids[1])
    assert [row["content"] for row in revisions] == [chunks[1]["content"]]


# -- conversations -------------------------------------------------------------


def _exchange(n, topic="pump"):
    return (
        f"> Question {n}: how do we size {topic} number {n} for the greenhouse loop?\n"
        f"Answer {n}: use a {n + 3} bar seal and check the flow after {n * 5} minutes.\n\n"
    )


class Sessions:
    """Two transcripts of two projects, mined together into ``wing_api``."""

    def __init__(self, root, palace):
        self.root, self.palace = root / ".claude" / "projects", palace
        self.alpha = self.root / "-Users-me-dev-alpha" / "s1.txt"
        self.beta = self.root / "-Users-me-dev-beta" / "s2.txt"
        _write(self.alpha, "".join(map(_exchange, range(4))))
        _write(self.beta, "".join(map(_exchange, range(10, 14))))
        self.mine()

    def mine(self):
        mine_convos(str(self.root), self.palace)

    def split(self):
        from mempalace.wing_split import apply_split, plan_split

        col = get_collection(self.palace, create=False)
        assert apply_split(col, plan_split(col, "wing_api", ["wing_api"]))["moved"]

    def assert_whole(self):
        for source in (self.alpha, self.beta):
            text = source.read_text(encoding="utf-8")
            stored = [doc for doc, _ in _rows(self.palace, source).values()]
            questions = [line for line in text.splitlines() if line.startswith("> ")]
            assert len(stored) == len(questions), stored
            for question in questions:
                assert sum(question in doc for doc in stored) == 1, question


@pytest.fixture
def sessions(tmp_path, palace_path):
    return Sessions(tmp_path, palace_path)


def test_a_bulk_conversation_mine_works_after_a_wing_split(sessions, monkeypatch):
    from mempalace import convo_miner

    sessions.split()
    split = _rows(sessions.palace)
    assert {meta["wing"] for _, meta in split.values()} == {"alpha", "beta"}

    sessions.mine()
    assert _rows(sessions.palace) == split

    # The next run knows both transcripts are filed without reading them again.
    with monkeypatch.context() as patched:
        patched.setattr(
            convo_miner,
            "normalize_conversations_with_mtime",
            lambda *_a, **_kw: pytest.fail("an unchanged transcript was read again"),
        )
        sessions.mine()

    # The last exchange grows and a new one follows.
    grown = "".join(map(_exchange, range(4))).rstrip("\n")
    _write(sessions.alpha, grown + "\nAnd bleed the line first.\n\n" + _exchange(4))
    sessions.mine()
    sessions.assert_whole()
    assert _find(sessions.palace, "bleed the line")[1] == "alpha"
    assert {row_id: _place(row) for row_id, row in _rows(sessions.palace).items()}.items() >= {
        row_id: _place(row) for row_id, row in split.items()
    }.items()

    # The transcript is rewritten in the middle.
    _write(sessions.alpha, sessions.alpha.read_text(encoding="utf-8").replace("4 bar", "44 bar"))
    sessions.mine()
    sessions.assert_whole()
    assert _find(sessions.palace, "44 bar")[1] == "alpha"


def test_a_grown_exchange_whose_room_changes_is_not_filed_twice(sessions):
    """The room is part of the id, so the grown exchange has another id."""
    sessions.split()
    wing = _find(sessions.palace, "Question 3:")[1]
    text = sessions.alpha.read_text(encoding="utf-8").rstrip("\n")
    _write(sessions.alpha, text + "\nerror bug crash failed broken fix issue debug workaround\n")
    sessions.mine()

    sessions.assert_whole()
    assert _find(sessions.palace, "workaround")[1] == wing


@pytest.mark.parametrize("where", [{"wing": "decisions"}, {"room": "decisions"}])
def test_a_moved_conversation_drawer_stays_put_through_later_mines(sessions, move, where):
    drawer_id, wing, room = _find(sessions.palace, "Question 1:")
    move(drawer_id, **where)
    moved = (drawer_id, where.get("wing", wing), where.get("room", room))

    sessions.mine()
    assert _find(sessions.palace, "Question 1:") == moved
    _write(sessions.alpha, "".join(map(_exchange, range(6))))
    _write(sessions.beta, "".join(map(_exchange, range(10, 16))))
    sessions.mine()
    sessions.assert_whole()
    assert _find(sessions.palace, "Question 1:") == moved

    _write(sessions.alpha, "".join(map(_exchange, [0, 90, 1, 2, 3, 4, 5])))
    sessions.mine()
    sessions.assert_whole()
    assert _find(sessions.palace, "Question 1:") == moved
    assert _find(sessions.palace, "Question 90:")[1] == wing


def test_a_conversation_drawer_moved_and_rewritten_is_left_alone(sessions, move):
    drawer_id, wing, room = _find(sessions.palace, "Question 1:")
    move(drawer_id, wing="decisions", content=HAND_WRITTEN)
    _write(sessions.alpha, "".join(map(_exchange, range(6))))
    sessions.mine()
    assert _find(sessions.palace, HAND_WRITTEN) == (drawer_id, "decisions", room)
    assert _find(sessions.palace, "Question 1:")[1] == wing
    before = _rows(sessions.palace)
    sessions.mine()
    assert _rows(sessions.palace) == before


@pytest.mark.parametrize("room", [None, "elsewhere"])
def test_a_drawer_moved_out_of_a_wing_with_a_longer_name_is_not_taken(tmp_path, palace_path, room):
    """``drawer_api_v2_...`` starts like an id of the wing ``api``."""
    source = tmp_path / "chats" / "s.txt"
    _write(source, "".join(map(_exchange, range(4))))
    for wing in ("api", "api_v2"):
        mine_convos(str(source.parent), palace_path, wing=wing)

    def of_wing(wing):
        return {i: row for i, row in _rows(palace_path).items() if row[1]["wing"] == wing}

    (taken,) = [i for i, row in of_wing("api_v2").items() if "Question 1:" in row[0]]
    where = {"wing": "decisions", **({"room": room} if room else {})}
    get_collection(palace_path, create=False).update(ids=[taken], metadatas=[where])
    moved = of_wing("decisions")
    own = of_wing("api")

    text = "".join(map(_exchange, range(5))).replace("4 bar", "4 bar (or maybe 5 bar)")
    _write(source, text)
    mine_convos(str(source.parent), palace_path, wing="api")
    assert of_wing("decisions") == moved
    assert of_wing("api").keys() > own.keys()
    assert len(of_wing("api")) == 5

    # The wing it was filed to does recognise it.
    mine_convos(str(source.parent), palace_path, wing="api_v2")
    assert len(of_wing("api_v2")) == 4
    ((doc, _),) = of_wing("decisions").values()
    assert "or maybe 5 bar" in doc


def test_a_wing_named_on_purpose_still_gets_its_own_copy_after_a_split(sessions):
    sessions.split()
    before = _rows(sessions.palace)
    mine_convos(str(sessions.root), sessions.palace, wing="archive")

    rows = _rows(sessions.palace)
    assert {row_id: rows[row_id] for row_id in before} == before
    copies = [doc for doc, meta in rows.values() if meta["wing"] == "archive"]
    assert sorted(copies) == sorted(doc for doc, _ in before.values())


def test_an_empty_transcript_moved_by_a_split_can_be_registered_again(sessions):
    empty = sessions.root / "-Users-me-dev-alpha" / "s3.txt"
    _write(empty, "hi\n")
    sessions.mine()
    sessions.split()
    _write(empty, "hello\n")
    sessions.mine()
    sessions.assert_whole()


# -- diaries -------------------------------------------------------------------


def test_a_moved_diary_entry_does_not_stop_the_next_ingest(tmp_path, palace_path, move):
    from mempalace.diary_ingest import ingest_diaries

    day = tmp_path / "diary" / "2026-04-13.md"
    entries = [f"## Entry {n}\nThe text of diary entry number {n}, long enough.\n" for n in (1, 2)]
    _write(day, "# 2026-04-13\n\n" + entries[0])
    ingest_diaries(str(day.parent), palace_path)
    drawer_id, _, _ = _find(palace_path, "entry number 1,")
    move(drawer_id, wing="decisions")

    _write(day, "# 2026-04-13\n\n" + "\n".join(entries))
    ingest_diaries(str(day.parent), palace_path)
    assert _find(palace_path, "entry number 1,")[:2] == (drawer_id, "decisions")
    assert _find(palace_path, "entry number 2,")[1] != "decisions"


def test_a_diary_closet_points_at_its_entry_around_a_moved_drawer(tmp_path, palace_path, move):
    from mempalace.diary_ingest import ingest_diaries
    from mempalace.palace import get_closets_collection

    day = tmp_path / "diary" / "2026-04-13.md"
    old = "## Entry one\nThe text of the first diary entry, long enough.\n"
    new = "## Entry zero\nSomething that happened before the first entry.\n"
    _write(day, "# 2026-04-13\n\n" + old)
    ingest_diaries(str(day.parent), palace_path)
    move(_find(palace_path, "first diary entry")[0], wing="decisions")
    _write(day, "# 2026-04-13\n\n" + new + "\n" + old)
    ingest_diaries(str(day.parent), palace_path)

    lines = "\n".join(get_closets_collection(palace_path).get()["documents"]).splitlines()
    pointers = {
        name: {line.rpartition("→")[2] for line in lines if name.lower() in line.lower()}
        for name in ("Entry zero", "Entry one")
    }
    assert pointers == {
        "Entry zero": {_find(palace_path, "before the first entry")[0]},
        "Entry one": {_find(palace_path, "first diary entry")[0]},
    }


# -- each backend --------------------------------------------------------------


@pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
def test_text_is_refiled_around_a_moved_drawer(tmp_path, backend):
    from mempalace.backends import PalaceRef, get_backend
    from mempalace.backends.embedding_wrapper import EmbeddingCollection
    from mempalace.ids import make_drawer_id_from_chunk
    from mempalace.palace import write_file_drawers

    col = EmbeddingCollection(
        get_backend(backend).get_collection(
            palace=PalaceRef(id=str(tmp_path), local_path=str(tmp_path)),
            collection_name="mempalace_drawers",
            create=True,
        )
    )
    source = "/src/notes.md"

    def refile(*texts):
        drawers = []
        for index, text in enumerate(texts):
            meta = {"wing": "w", "room": "r", "source_file": source, "chunk_index": index}
            meta["normalize_version"] = 2
            drawers.append((make_drawer_id_from_chunk("w", "r", source, index), text, meta))
        write_file_drawers(col, source, drawers, owner="project", palace_path=str(tmp_path))
        got = col.get(include=["documents", "metadatas"])
        assert {meta["chunk_total"] for meta in got["metadatas"]} == {len(texts)}
        return {
            doc: (row_id, meta["wing"], meta["chunk_index"])
            for row_id, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
        }

    moved = make_drawer_id_from_chunk("w", "r", source, 1)
    refile("first text", "second text", "third text")
    col.update(ids=[moved], metadatas=[{"wing": "elsewhere"}])

    filed = refile("first text", "inserted text", "second text", "third text")
    assert len(filed) == 4
    assert filed["second text"] == (moved, "elsewhere", 2)
    assert {filed[text][1] for text in filed if text != "second text"} == {"w"}
    assert refile("first text", "inserted text", "second text", "third text") == filed

    # Its text is gone from the source: no other text takes its place.
    filed = refile("first text", "inserted text", "third text")
    assert {wing for _, wing, _ in filed.values()} == {"w"}

    # Rewritten by hand as well: no re-file touches it, not even an empty one.
    col.update(
        ids=[filed["third text"][0]],
        documents=["my own text"],
        metadatas=[{"wing": "elsewhere", "rewritten_at": "2026-01-01T00:00:00+00:00"}],
    )
    own = col.get(where={"wing": "elsewhere"}, include=["documents", "metadatas"])
    drawer = (make_drawer_id_from_chunk("w", "r", source, 0), "first text")
    meta = {"wing": "w", "room": "r", "source_file": source, "chunk_index": 0}
    meta["normalize_version"] = 2
    for drawers in ([(*drawer, meta)], []):
        write_file_drawers(col, source, drawers, owner="project", palace_path=str(tmp_path))
        assert col.count() == 1 + len(drawers)
        assert col.get(where={"wing": "elsewhere"}, include=["documents", "metadatas"]) == own


# -- real collisions -----------------------------------------------------------


def _give_ids_to_another_source(palace, source):
    """Make the drawers of ``source`` belong to another file, as a hash collision would."""
    ids = list(_rows(palace, source))
    get_collection(palace, create=False).update(
        ids=ids, metadatas=[{"source_file": "/elsewhere/other.md"} for _ in ids]
    )
    return {row_id: row for row_id, row in _rows(palace).items() if row_id in ids}


def test_a_real_collision_fails_its_file_and_mines_the_others(project, capsys):
    taken = _give_ids_to_another_source(project.palace, project.doc)
    _write(project.other, _doc("oscar", "papa"))

    with pytest.raises(MineFileErrors) as exc:
        project.mine()

    assert [os.path.basename(path) for path in exc.value.failed_files] == ["a_notes.md"]
    assert "/elsewhere/other.md" in capsys.readouterr().err
    assert _find(project.palace, "papa050")
    rows = _rows(project.palace)
    assert {row_id: rows[row_id] for row_id in taken} == taken


def test_a_real_collision_fails_its_transcript_and_mines_the_others(sessions, capsys):
    taken = _give_ids_to_another_source(sessions.palace, sessions.alpha)
    _write(sessions.alpha, "".join(map(_exchange, range(5))))
    _write(sessions.beta, "".join(map(_exchange, range(10, 15))))

    with pytest.raises(MineFileErrors) as exc:
        sessions.mine()

    assert [os.path.basename(path) for path in exc.value.failed_files] == ["s1.txt"]
    assert CollisionError.__name__ in capsys.readouterr().err
    assert _find(sessions.palace, "Question 14:")
    rows = _rows(sessions.palace)
    assert {row_id: rows[row_id] for row_id in taken} == taken
