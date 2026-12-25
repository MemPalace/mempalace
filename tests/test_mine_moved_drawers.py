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
    before = _find(sessions.palace, "Question 3:")
    text = sessions.alpha.read_text(encoding="utf-8").rstrip("\n")
    _write(sessions.alpha, text + "\nerror bug crash failed broken fix issue debug workaround\n")
    sessions.mine()

    sessions.assert_whole()
    assert _find(sessions.palace, "workaround") == before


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
        write_file_drawers(col, source, drawers, owner="project")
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
