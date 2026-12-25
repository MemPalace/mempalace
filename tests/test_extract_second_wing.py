"""Extracting the same office documents into a second wing.

``mine --mode extract`` follows the rule of a project mine
(``test_mine_second_wing.py``): a wing named with ``--wing`` gets its own copy,
and without a name a filed document stays in the wing that holds it.
"""

import os

import pytest

from mempalace import format_miner
from mempalace.format_miner import ExtractionStatus, chunk_text, mine_formats
from mempalace.metadata_types import is_bookkeeping
from mempalace.palace import MineFileErrors, get_collection


def _text(*names):
    return "\n\n".join(" ".join(f"{name}{n:03d}" for n in range(75)) for name in names)


class Docs:
    """``parent/`` with a folder ``sub/`` that is also mined on its own."""

    def __init__(self, root, palace, monkeypatch):
        self.root, self.palace = (root / "parent").resolve(), palace
        self.sub = self.root / "sub"
        self.sub.mkdir(parents=True)
        self.a, self.b = self.sub / "a.docx", self.sub / "b.docx"
        self._mtime = 1_800_000_000
        self.extracted = []
        self.status = ExtractionStatus.OK
        monkeypatch.setattr(format_miner, "extract_text", self._extract)
        self.write(self.a, "alpha", "bravo", "charlie")
        self.write(self.b, "oscar")

    def _extract(self, path):
        self.extracted.append(path.name)
        ok = self.status == ExtractionStatus.OK
        return (path.read_text(encoding="utf-8") if ok else None), self.status

    def write(self, path, *names):
        path.write_text(_text(*names), encoding="utf-8")
        self._mtime += 10
        os.utime(path, (self._mtime, self._mtime))

    def mine(self, folder, wing=None):
        mine_formats(str(folder), self.palace, wing=wing)

    def rows(self, path=None, wing=None, markers=False):
        got = get_collection(self.palace, create=False).get(include=["documents", "metadatas"])
        return {
            row_id: (doc, meta)
            for row_id, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
            if is_bookkeeping(meta, row_id) == markers
            and (path is None or meta["source_file"] == str(path))
            and (wing is None or meta["wing"] == wing)
        }

    def assert_whole(self, path, *wings):
        """These wings together hold the document's current text exactly once."""
        chunks = chunk_text(path.read_text(encoding="utf-8"), str(path))
        stored = [doc for doc, meta in self.rows(path).values() if meta["wing"] in wings]
        assert sorted(stored) == sorted(chunk["content"] for chunk in chunks)


@pytest.fixture(params=["chroma", "sqlite_exact"])
def docs(request, tmp_path, monkeypatch):
    if request.param == "sqlite_exact":
        monkeypatch.setenv("MEMPALACE_BACKEND", "sqlite_exact")
    return Docs(tmp_path, str(tmp_path / "palace"), monkeypatch)


def test_a_named_second_wing_gets_its_own_copy(docs, capsys):
    docs.mine(docs.root, "parent")
    first = docs.rows()
    capsys.readouterr()

    docs.mine(docs.sub, "sub")
    assert "keeps its own copy: parent (2 files)" in capsys.readouterr().out
    assert docs.rows(wing="parent") == first
    for path in (docs.a, docs.b):
        docs.assert_whole(path, "sub")

    # Both copies are complete: nothing is extracted or filed again.
    both = docs.rows()
    docs.extracted.clear()
    docs.mine(docs.root, "parent")
    docs.mine(docs.sub, "sub")
    docs.mine(docs.sub)
    assert docs.extracted == []
    assert docs.rows() == both
    assert "own copy" not in capsys.readouterr().out


def test_an_edited_document_is_updated_in_the_mined_wing_only(docs):
    docs.mine(docs.root, "parent")
    first = docs.rows(docs.a)

    # The edit drops chunks, so the mine has stale drawers to remove.
    docs.write(docs.a, "alpha")
    docs.mine(docs.sub, "sub")
    docs.assert_whole(docs.a, "sub")
    assert docs.rows(docs.a, "parent") == first

    docs.write(docs.a, "delta")
    docs.mine(docs.sub, "sub")
    docs.assert_whole(docs.a, "sub")
    assert docs.rows(docs.a, "parent") == first

    docs.mine(docs.root, "parent")
    docs.assert_whole(docs.a, "parent")
    docs.assert_whole(docs.a, "sub")


def test_without_a_named_wing_a_filed_document_stays_where_it_is(docs, capsys):
    docs.mine(docs.root, "team")
    docs.write(docs.a, "alpha", "delta")
    new = docs.sub / "c.docx"
    docs.write(new, "tango")
    capsys.readouterr()
    docs.extracted.clear()

    docs.mine(docs.sub)
    assert docs.extracted == ["a.docx", "c.docx"]
    out = capsys.readouterr().out
    assert "Already filed in another wing, and kept there: team (2 files)" in out
    assert "--wing sub files a copy in sub too" in out
    docs.assert_whole(docs.a, "team")
    assert set(docs.rows(wing="sub")) == set(docs.rows(new))
    docs.assert_whole(new, "sub")

    before = docs.rows()
    docs.mine(docs.sub)
    assert docs.rows() == before

    docs.mine(docs.sub, "sub")
    for path in (docs.a, docs.b, new):
        docs.assert_whole(path, "sub")
    docs.assert_whole(docs.a, "team")


@pytest.mark.parametrize("wing", ["sub", None])
def test_an_emptied_document_leaves_only_the_mined_copy(docs, wing):
    docs.mine(docs.root, "parent")
    if wing:
        docs.mine(docs.sub, wing)
    first = docs.rows(docs.a, "parent")
    docs.write(docs.a)

    docs.mine(docs.sub, wing)
    held = wing or "parent"
    assert not docs.rows(docs.a, held)
    assert [meta["wing"] for _, meta in docs.rows(docs.a, markers=True).values()] == [held]
    if wing:
        assert docs.rows(docs.a, "parent") == first

    docs.extracted.clear()
    docs.mine(docs.sub, wing)
    assert docs.extracted == []

    # Once it has text again, the marker goes and the text is filed there.
    docs.write(docs.a, "alpha", "delta")
    docs.mine(docs.sub, wing)
    docs.assert_whole(docs.a, held)
    assert not docs.rows(docs.a, markers=True)


def test_a_failed_extraction_into_a_second_wing_leaves_the_first_alone(docs, capsys):
    docs.mine(docs.root, "parent")
    first = docs.rows()
    capsys.readouterr()

    docs.status = ExtractionStatus.SKIP_EXTRACTION_ERROR
    docs.mine(docs.sub, "sub")
    assert docs.rows() == first
    assert {meta["wing"] for _, meta in docs.rows(markers=True).values()} == {"sub"}
    assert "own copy" not in capsys.readouterr().out


def test_a_moved_drawer_still_belongs_to_the_copy_it_came_from(docs):
    docs.mine(docs.root, "parent")
    docs.mine(docs.sub, "sub")
    (moved,) = [i for i, row in docs.rows(docs.a, "parent").items() if "bravo050" in row[0]]
    (into_sub,) = [i for i, row in docs.rows(docs.a, "parent").items() if "alpha050" in row[0]]
    get_collection(docs.palace).update(
        ids=[moved, into_sub], metadatas=[{"wing": "decisions"}, {"wing": "sub"}]
    )

    before = docs.rows()
    docs.extracted.clear()
    docs.mine(docs.root, "parent")
    docs.mine(docs.sub, "sub")
    assert docs.extracted == []
    assert docs.rows() == before

    # Text the document no longer has leaves with the copy it belongs to.
    docs.write(docs.a, "charlie", "delta")
    docs.mine(docs.sub, "sub")
    assert {moved, into_sub} <= set(docs.rows(docs.a))
    docs.mine(docs.root, "parent")
    assert not {moved, into_sub} & set(docs.rows(docs.a))
    docs.assert_whole(docs.a, "parent")
    docs.assert_whole(docs.a, "sub")


def test_an_interrupted_second_copy_is_finished_by_the_next_mine(docs, monkeypatch):
    docs.mine(docs.root, "parent")
    collection_type = type(get_collection(docs.palace))

    def killed(*_args, **_kwargs):
        raise RuntimeError("killed before the copy was marked complete")

    with monkeypatch.context() as patched:
        patched.setattr(collection_type, "update", killed)
        with pytest.raises(MineFileErrors):
            docs.mine(docs.sub, "sub")

    docs.extracted.clear()
    docs.mine(docs.sub, "sub")
    assert docs.extracted == ["a.docx", "b.docx"]
    for path in (docs.a, docs.b):
        docs.assert_whole(path, "parent")
        docs.assert_whole(path, "sub")
