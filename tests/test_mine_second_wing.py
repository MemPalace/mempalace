"""Mining the same project files into a second wing.

The "already filed" check and the stale-drawer prune looked at the path only.
``mine parent`` and then ``mine parent/sub --wing sub`` filed nothing in
``sub``, and a changed file mined into ``sub`` lost its drawers in ``parent``.
"""

import os

import pytest

from mempalace.metadata_types import is_bookkeeping
from mempalace.miner import chunk_text, mine
from mempalace.palace import get_closets_collection, get_collection


def _paragraph(name):
    return " ".join(f"{name}{n:03d}" for n in range(75))


class Tree:
    """``parent/`` with a folder ``sub/`` that is also mined on its own."""

    def __init__(self, root, palace):
        self.root, self.palace = root / "parent", palace
        self.sub = self.root / "sub"
        self.sub.mkdir(parents=True)
        self.a, self.b = self.sub / "a.md", self.sub / "b.md"
        self._mtime = 1_800_000_000
        self.write(self.a, "alpha", "bravo", "charlie")
        self.write(self.b, "oscar")

    def write(self, path, *names):
        path.write_text("\n\n".join(map(_paragraph, names)) + "\n", encoding="utf-8")
        self._mtime += 10
        os.utime(path, (self._mtime, self._mtime))

    def mine(self, folder, wing=None):
        mine(str(folder), self.palace, wing_override=wing)

    def rows(self, path=None, wing=None):
        got = get_collection(self.palace, create=False).get(include=["documents", "metadatas"])
        return {
            row_id: (doc, meta)
            for row_id, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
            if not is_bookkeeping(meta, row_id)
            and (path is None or meta["source_file"] == str(path.resolve()))
            and (wing is None or meta["wing"] == wing)
        }

    def assert_whole(self, path, *wings):
        """These wings together hold the file's current text exactly once."""
        chunks = chunk_text(path.read_text(encoding="utf-8"), str(path))
        stored = [doc for doc, meta in self.rows(path).values() if meta["wing"] in wings]
        assert sorted(stored) == sorted(chunk["content"] for chunk in chunks)

    def closet_wings(self, path):
        got = get_closets_collection(self.palace).get(
            where={"source_file": str(path.resolve())}, include=["metadatas"]
        )
        return {meta["wing"] for meta in got["metadatas"]}


@pytest.fixture(params=["chroma", "sqlite_exact", "without a bulk read"])
def tree(request, tmp_path, monkeypatch):
    """With and without the one-pass read of what is already filed."""
    import mempalace.palace as palace_pkg

    if request.param == "sqlite_exact":
        monkeypatch.setenv("MEMPALACE_BACKEND", "sqlite_exact")
    if request.param == "without a bulk read":
        monkeypatch.setattr(palace_pkg, "_fast_collection_metadata", lambda *_a, **_k: None)
    return Tree(tmp_path, str(tmp_path / "palace"))


def test_a_named_second_wing_gets_its_own_copy(tree, capsys):
    tree.mine(tree.root, "parent")
    first = tree.rows()
    capsys.readouterr()

    tree.mine(tree.sub, "sub")
    assert "keeps its own copy: parent (2 files)" in capsys.readouterr().out
    assert tree.rows(wing="parent") == first
    for path in (tree.a, tree.b):
        tree.assert_whole(path, "sub")
        assert tree.closet_wings(path) == {"parent", "sub"}

    # Both copies are complete, so nothing is left to file in either wing.
    both = tree.rows()
    tree.mine(tree.root, "parent")
    tree.mine(tree.sub, "sub")
    tree.mine(tree.sub)
    assert tree.rows() == both


def test_an_edited_file_is_updated_in_the_mined_wing_only(tree):
    tree.mine(tree.root, "parent")
    tree.mine(tree.sub, "sub")
    first = tree.rows(tree.a, "parent")

    # The edit drops chunks, so the mine has stale drawers to remove.
    tree.write(tree.a, "alpha")
    tree.mine(tree.sub, "sub")
    tree.assert_whole(tree.a, "sub")
    assert tree.rows(tree.a, "parent") == first
    assert tree.closet_wings(tree.a) == {"parent", "sub"}

    tree.mine(tree.root, "parent")
    tree.assert_whole(tree.a, "parent")
    tree.assert_whole(tree.a, "sub")


def test_an_edited_file_mined_first_into_a_second_wing_stays_in_the_first(tree):
    tree.mine(tree.root, "parent")
    first = tree.rows(tree.a)
    tree.write(tree.a, "alpha", "delta")
    tree.mine(tree.sub, "sub")

    tree.assert_whole(tree.a, "sub")
    assert tree.rows(tree.a, "parent") == first


def test_without_a_named_wing_a_filed_file_stays_where_it_is(tree, capsys):
    """A renamed wing, or a hook that mines without ``--wing``, doubles nothing."""
    tree.mine(tree.root, "parent")
    tree.write(tree.a, "alpha", "delta")
    new = tree.sub / "c.md"
    tree.write(new, "tango")
    rooms = {meta["room"] for _, meta in tree.rows().values()}
    capsys.readouterr()

    tree.mine(tree.sub)
    out = capsys.readouterr().out
    assert "Already filed in another wing, and kept there: parent (2 files)" in out
    assert "--wing sub files a copy in sub too" in out
    assert {meta["wing"] for path in (tree.a, tree.b) for _, meta in tree.rows(path).values()} == {
        "parent"
    }
    assert {meta["room"] for _, meta in tree.rows(wing="parent").values()} == rooms
    tree.assert_whole(tree.a, "parent")
    tree.assert_whole(new, "sub")

    before = tree.rows()
    tree.mine(tree.sub)
    tree.mine(tree.root)
    assert tree.rows() == before

    # The wing it names on purpose still gets its copy.
    tree.mine(tree.sub, "sub")
    for path in (tree.a, tree.b, new):
        tree.assert_whole(path, "sub")
    tree.assert_whole(tree.a, "parent")


def test_a_drawer_moved_out_of_one_copy_still_belongs_to_it(tree):
    tree.mine(tree.root, "parent")
    tree.mine(tree.sub, "sub")
    (moved,) = [i for i, row in tree.rows(tree.a, "parent").items() if "bravo050" in row[0]]
    get_collection(tree.palace).update(ids=[moved], metadatas=[{"wing": "decisions"}])

    before = tree.rows()
    tree.mine(tree.root, "parent")
    tree.mine(tree.sub, "sub")
    assert tree.rows() == before

    tree.write(tree.a, "alpha", "bravo", "charlie", "delta")
    for _ in range(2):
        tree.mine(tree.root, "parent")
        tree.mine(tree.sub, "sub")
        assert set(tree.rows(tree.a, "decisions")) == {moved}
        tree.assert_whole(tree.a, "parent", "decisions")
        tree.assert_whole(tree.a, "sub")

    # Text the source no longer has leaves with the copy it belongs to.
    tree.write(tree.a, "alpha", "charlie", "delta")
    tree.mine(tree.sub, "sub")
    assert set(tree.rows(tree.a, "decisions")) == {moved}
    tree.mine(tree.root, "parent")
    assert not tree.rows(tree.a, "decisions")
    tree.assert_whole(tree.a, "parent")
    tree.assert_whole(tree.a, "sub")


def test_a_drawer_moved_into_a_wing_stays_when_that_wing_gets_its_copy(tree):
    tree.mine(tree.root, "parent")
    (moved,) = [i for i, row in tree.rows(tree.a).items() if "bravo050" in row[0]]
    get_collection(tree.palace).update(ids=[moved], metadatas=[{"wing": "sub"}])
    first = tree.rows(tree.a)

    tree.mine(tree.sub, "sub")
    after = tree.rows(tree.a)
    assert {row_id: after[row_id] for row_id in first} == first
    copy = [doc for row_id, (doc, _) in after.items() if row_id not in first]
    assert sorted(copy) == sorted(doc for doc, _ in first.values())
    tree.mine(tree.root, "parent")
    assert tree.rows(tree.a) == after


def test_without_a_named_wing_the_copy_filed_last_is_updated(tree):
    tree.mine(tree.root, "one")
    tree.mine(tree.root, "two")
    tree.write(tree.a, "alpha")
    tree.mine(tree.sub, "two")
    tree.write(tree.a, "alpha", "delta")
    tree.mine(tree.sub)
    tree.assert_whole(tree.a, "two")
    before = tree.rows()
    tree.mine(tree.sub)
    assert tree.rows() == before


def test_an_interrupted_second_copy_is_finished_by_the_next_mine(tree, monkeypatch):
    import mempalace.miner as miner_mod

    tree.mine(tree.root, "parent")

    class Killed(BaseException):
        pass

    def killed(*_args):
        raise Killed

    with monkeypatch.context() as patched:
        patched.setattr(miner_mod, "upsert_closet_lines", killed)
        with pytest.raises(Killed):
            tree.mine(tree.sub, "sub")

    # The complete copy in ``parent`` does not make the one in ``sub`` look done.
    tree.mine(tree.sub, "sub")
    for path in (tree.a, tree.b):
        tree.assert_whole(path, "parent")
        tree.assert_whole(path, "sub")
        assert tree.closet_wings(path) == {"parent", "sub"}


@pytest.mark.parametrize("wing", ["sub", None])
def test_llm_closets_are_rebuilt_per_copy(tree, monkeypatch, wing):
    from mempalace import closet_llm

    tree.mine(tree.root, "parent")
    tree.mine(tree.sub, "sub")
    # The same wing in another spelling is still the same copy.
    respelled = next(iter(tree.rows(tree.a, "sub")))
    get_collection(tree.palace).update(ids=[respelled], metadatas=[{"wing": "Sub"}])
    requests = []

    def call_llm(_cfg, source, name, _room, content):
        requests.append((os.path.basename(source), name.lower(), content))
        return {"topics": ["rebuilt"], "quotes": [], "summary": ""}, None

    monkeypatch.setattr(closet_llm, "_call_llm", call_llm)
    cfg = closet_llm.LLMConfig(endpoint="http://127.0.0.1:11434/v1", model="m")
    closet_llm.regenerate_closets(tree.palace, wing=wing, cfg=cfg)

    wings = [wing] if wing else ["parent", "sub"]
    assert sorted(request[:2] for request in requests) == [
        (path.name, name) for path in (tree.a, tree.b) for name in wings
    ]
    for path in (tree.a, tree.b):
        got = get_closets_collection(tree.palace).get(
            where={"source_file": str(path.resolve())}, include=["documents", "metadatas"]
        )
        rebuilt = {
            meta["wing"].lower(): ("generated_by" in meta, doc)
            for meta, doc in zip(got["metadatas"], got["documents"])
        }
        assert {name: llm for name, (llm, _) in rebuilt.items()} == {
            "parent": wing is None,
            "sub": True,
        }
        for name in wings:
            # One copy's text in the request, and that copy's drawers in the closet.
            rows = {i: row for i, row in tree.rows(path).items() if row[1]["wing"].lower() == name}
            (content,) = [r[2] for r in requests if r[:2] == (path.name, name)]
            assert sorted(content.split("\n\n")) == sorted(
                "\n\n".join(doc for doc, _ in rows.values()).split("\n\n")
            )
            pointed = rebuilt[name][1].splitlines()[0].rsplit("→", 1)[1].split(",")
            assert set(pointed) <= set(rows)


def test_neighbor_context_comes_from_the_copy_of_the_hit():
    from mempalace.searcher import _enrich_closet_hits

    class Drawers:
        documents = [f"{wing} chunk {n}" for n in range(3) for wing in ("parent", "sub")]
        metadatas = [
            {"wing": wing, "chunk_index": n} for n in range(3) for wing in ("parent", "sub")
        ]

        def get(self, **_kwargs):
            return self

    hit = {
        "matched_via": "closet",
        "wing": "sub",
        "text": "sub chunk 1",
        "_chunk_index": 1,
        "_source_file_full": "/p/sub/a.md",
    }
    _enrich_closet_hits([hit], Drawers())
    assert hit["context"] == "sub chunk 0\n\nsub chunk 2"
    assert (hit["drawer_index"], hit["total_drawers"]) == (1, 3)
