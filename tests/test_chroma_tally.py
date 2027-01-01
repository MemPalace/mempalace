"""Wing/room counts kept across writes, so status does not recount the palace.

Every test compares the kept counts with a full count of the database and
checks how many full counts were needed to get there.
"""

import os
import random
import shutil
import sqlite3
from contextlib import closing

import chromadb
import pytest
from _mcp_server_helpers import _patch_mcp_server

from mempalace.backends import PalaceRef, chroma_sqlite
from mempalace.backends.chroma import ChromaBackend

_DRAWERS = "mempalace_drawers"
_CLOSETS = "mempalace_closets"


@pytest.fixture
def backend():
    backend = ChromaBackend()
    yield backend
    backend.close()


@pytest.fixture
def open_collection(backend, palace_path):
    def open_(name=_DRAWERS):
        return backend.get_collection(
            palace=PalaceRef(id=palace_path, local_path=palace_path),
            collection_name=name,
            create=True,
        )

    return open_


@pytest.fixture
def drawers(open_collection):
    col = open_collection()
    _add(col, {"a1": ("alpha", "x"), "a2": ("alpha", "y"), "b1": ("beta", "x")})
    return col


@pytest.fixture
def full_counts(monkeypatch):
    """One entry per full count of a palace."""
    calls = []
    real = chroma_sqlite._sqlite_wing_room_counts

    def counted(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    counted.real = real
    monkeypatch.setattr(chroma_sqlite, "_sqlite_wing_room_counts", counted)
    return calls


@pytest.fixture
def taxonomy(monkeypatch, config, kg, drawers, full_counts):
    """What status and ``list_wings`` read, checked against a full count."""
    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    real = chroma_sqlite._sqlite_wing_room_counts.real

    def read():
        total, wings = mcp_server._sqlite_taxonomy()
        expected_total, expected = real(config.palace_path, config.collection_name)
        assert total == expected_total
        assert wings == {
            "unknown" if wing == "?" else wing: {
                "unknown" if room == "?" else room: n for room, n in rooms.items()
            }
            for wing, rooms in expected.items()
        }
        return wings

    read()
    full_counts.clear()
    return read


def _add(col, rows, method="add"):
    getattr(col, method)(
        ids=list(rows),
        documents=[f"text of {row_id}" for row_id in rows],
        metadatas=[{"wing": wing, "room": room} for wing, room in rows.values()],
    )


# ── Writes of this process ────────────────────────────────────────────


def test_add_moves_the_counts(taxonomy, drawers, full_counts):
    _add(drawers, {"a3": ("alpha", "x"), "c1": ("gamma", "z")})
    assert taxonomy() == {"alpha": {"x": 2, "y": 1}, "beta": {"x": 1}, "gamma": {"z": 1}}
    assert full_counts == []


def test_adding_a_stored_id_changes_nothing(taxonomy, drawers, full_counts):
    """Chroma logs the record and keeps the stored row."""
    _add(drawers, {"a1": ("other", "other")})
    assert taxonomy() == {"alpha": {"x": 1, "y": 1}, "beta": {"x": 1}}
    assert full_counts == []


def test_upsert_moves_an_existing_drawer(taxonomy, drawers, full_counts):
    _add(drawers, {"a1": ("beta", "x"), "c1": ("gamma", "z")}, method="upsert")
    assert taxonomy() == {"alpha": {"y": 1}, "beta": {"x": 2}, "gamma": {"z": 1}}
    assert full_counts == []


def test_update_of_metadata_moves_a_drawer(taxonomy, drawers, full_counts):
    drawers.update(ids=["a1", "not-stored"], metadatas=[{"room": "y"}, {"room": "y"}])
    assert taxonomy() == {"alpha": {"y": 2}, "beta": {"x": 1}}
    assert full_counts == []


def test_delete_by_id_drops_an_emptied_wing(taxonomy, drawers, full_counts):
    drawers.delete(ids=["b1", "not-stored"])
    assert taxonomy() == {"alpha": {"x": 1, "y": 1}}
    assert full_counts == []


@pytest.mark.parametrize("ids", [None, ["a1", "b1"]])
def test_delete_by_filter(taxonomy, drawers, full_counts, ids):
    drawers.delete(ids=ids, where={"wing": "alpha"})
    assert taxonomy() == (
        {"beta": {"x": 1}} if ids is None else {"alpha": {"y": 1}, "beta": {"x": 1}}
    )
    assert full_counts == []


def test_bookkeeping_and_unfiled_rows_count_as_in_a_full_count(taxonomy, drawers, full_counts):
    drawers.add(
        ids=["registry", "sentinel", "no-room", "number"],
        documents=["r", "s", "n", "7"],
        metadatas=[
            {"wing": "alpha", "room": "_registry", "ingest_mode": "registry"},
            {"wing": "alpha", "room": "x", "is_sentinel": True},
            {"wing": "alpha"},
            {"wing": 7, "room": "x"},
        ],
    )
    assert taxonomy() == {
        "alpha": {"x": 1, "y": 1, "unknown": 1},
        "beta": {"x": 1},
        "7": {"x": 1},
    }
    assert full_counts == []


def test_batch_larger_than_one_lookup(taxonomy, drawers, full_counts):
    _add(drawers, {f"n{i}": ("alpha", f"room{i % 3}") for i in range(1201)})
    assert sum(taxonomy()["alpha"].values()) == 1203
    assert full_counts == []


def test_writes_to_another_collection_keep_the_counts(
    taxonomy, drawers, open_collection, full_counts
):
    closets = open_collection(_CLOSETS)
    _add(closets, {"k1": ("alpha", "x"), "k2": ("alpha", "x")})
    taxonomy()
    # The closet write moved the shared log on; the next drawer still follows.
    _add(drawers, {"a3": ("alpha", "x")})
    _add(closets, {"k3": ("alpha", "x")})
    assert taxonomy() == {"alpha": {"x": 2, "y": 1}, "beta": {"x": 1}}
    assert full_counts == []


def test_no_match_delete_after_a_closet_write_keeps_the_counts(
    taxonomy, drawers, open_collection, full_counts
):
    closets = open_collection(_CLOSETS)
    _add(closets, {"k1": ("alpha", "x")})
    drawers.delete(where={"wing": "no-such-wing"})
    assert taxonomy() == {"alpha": {"x": 1, "y": 1}, "beta": {"x": 1}}
    assert full_counts == []


def test_random_writes_agree_with_a_full_count(taxonomy, drawers, full_counts):
    rng = random.Random(3060)

    def rows():
        return {
            f"d{rng.randrange(30)}": (f"w{rng.randrange(3)}", f"r{rng.randrange(3)}")
            for _ in range(rng.randrange(1, 6))
        }

    for _ in range(60):
        step = rng.randrange(4)
        if step == 0:
            _add(drawers, rows(), method="upsert")
        elif step == 1:
            _add(drawers, rows())
        elif step == 2:
            drawers.delete(ids=list(rows()))
        else:
            drawers.delete(where={"$and": [{"wing": "w1"}, {"room": f"r{rng.randrange(3)}"}]})
        taxonomy()
    assert full_counts == []


# ── Everything else recounts ──────────────────────────────────────────


@pytest.mark.parametrize("then_write_here", [False, True])
def test_an_untracked_writer_causes_one_recount(
    taxonomy, drawers, palace_path, full_counts, then_write_here
):
    client = chromadb.PersistentClient(path=palace_path)
    try:
        client.get_collection(_DRAWERS).add(
            ids=["peer"],
            embeddings=drawers.get(ids=["a1"], include=["embeddings"]).embeddings,
            metadatas=[{"wing": "alpha", "room": "x"}],
        )
        if then_write_here:
            _add(drawers, {"a3": ("alpha", "x")})
        assert taxonomy()["alpha"]["x"] == (3 if then_write_here else 2)
        taxonomy()
        assert len(full_counts) == 1
    finally:
        client.close()


def test_an_untracked_write_during_ours_causes_a_recount(
    monkeypatch, taxonomy, drawers, palace_path, full_counts
):
    """The log then holds more records than we wrote."""
    native = drawers._collection
    embedding = drawers.get(ids=["a1"], include=["embeddings"]).embeddings

    class Racing:
        name = native.name

        def add(self, **kwargs):
            native.add(ids=["peer"], embeddings=embedding, metadatas=[{"wing": "p", "room": "p"}])
            native.add(**kwargs)

    monkeypatch.setattr(drawers, "_call", lambda operation, **_: operation(Racing()))
    _add(drawers, {"a3": ("alpha", "x")})
    assert taxonomy()["p"] == {"p": 1}
    assert len(full_counts) == 1


def test_a_failed_write_keeps_correct_counts(monkeypatch, taxonomy, drawers, full_counts):
    def commit_then_raise(operation, **_):
        operation(drawers._collection)
        raise RuntimeError("failed after the commit")

    with monkeypatch.context() as patched:
        patched.setattr(drawers, "_call", commit_then_raise)
        with pytest.raises(RuntimeError, match="after the commit"):
            _add(drawers, {"a3": ("alpha", "x")})
    assert taxonomy()["alpha"]["x"] == 2
    assert len(full_counts) == 1


def test_a_refused_write_keeps_the_counts(taxonomy, drawers, full_counts):
    with pytest.raises(Exception):
        drawers.add(ids=["dup", "dup"], documents=["1", "2"], metadatas=[{"wing": "a"}] * 2)
    taxonomy()
    assert full_counts == []


def test_a_tracking_error_never_fails_the_write(monkeypatch, taxonomy, drawers, full_counts):
    def broken(*_args):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patched:
        patched.setattr(chroma_sqlite, "wing_rooms_of_ids", broken)
        _add(drawers, {"a3": ("alpha", "x")})
    assert taxonomy()["alpha"]["x"] == 2
    assert len(full_counts) == 1


def test_a_recreated_collection_recounts(
    taxonomy, drawers, backend, open_collection, palace_path, full_counts
):
    backend.delete_collection(palace_path, _DRAWERS)
    _add(open_collection(), {"n1": ("new", "x")})
    assert taxonomy() == {"new": {"x": 1}}
    assert len(full_counts) == 1


def test_a_replaced_database_file_recounts(taxonomy, palace_path, full_counts):
    """A restored copy can stand at the same log position with other rows."""
    db = os.path.join(palace_path, "chroma.sqlite3")
    shutil.copy2(db, db + ".new")
    with closing(sqlite3.connect(db + ".new")) as conn, conn:
        conn.execute("UPDATE embedding_metadata SET string_value='moved' WHERE key='wing'")
    try:
        os.replace(db + ".new", db)
    except PermissionError:
        pytest.skip("an open database cannot be replaced on Windows")
    assert set(taxonomy()) == {"moved"}
    assert len(full_counts) == 1


def test_reconnect_forgets_the_counts(monkeypatch, taxonomy, palace_path, full_counts):
    """An in-place SQL edit is invisible to Chroma's log; reconnect is the way
    to make the server see it."""
    from mempalace import mcp_server

    with closing(sqlite3.connect(os.path.join(palace_path, "chroma.sqlite3"))) as conn, conn:
        conn.execute("UPDATE embedding_metadata SET string_value='moved' WHERE key='wing'")
    mcp_server.tool_reconnect()
    assert set(taxonomy()) == {"moved"}
    assert len(full_counts) == 1


def test_forget_drops_only_the_palaces_counts(taxonomy, palace_path, full_counts):
    from mempalace.backends import _chroma_tally

    key = _chroma_tally._tally_key(palace_path, _DRAWERS)
    other = _chroma_tally._tally_key(palace_path + "-other", _DRAWERS)
    assert key in _chroma_tally._tallies
    _chroma_tally._tallies[other] = _chroma_tally._tallies[key]
    _chroma_tally.forget(palace_path)
    assert key not in _chroma_tally._tallies
    assert other in _chroma_tally._tallies


def test_blob_seq_ids_fall_back_to_counting(taxonomy, palace_path, full_counts):
    """Palaces from old Chroma versions store a position that cannot be compared."""
    with closing(sqlite3.connect(os.path.join(palace_path, "chroma.sqlite3"))) as conn, conn:
        conn.execute("UPDATE max_seq_id SET seq_id = x'0000000000000003'")
    from mempalace.backends._chroma_tally import wing_room_counts

    for expected in (1, 2):
        assert wing_room_counts(palace_path, _DRAWERS)[0] == 3
        assert len(full_counts) == expected


def test_a_process_that_never_counts_does_no_lookups(monkeypatch, drawers):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("no count to keep, so nothing to look up")

    from mempalace.backends import _chroma_tally

    monkeypatch.setattr(_chroma_tally, "_snapshot", unexpected)
    monkeypatch.setattr(drawers, "_ids_to_delete", unexpected)
    _add(drawers, {"a3": ("alpha", "x")})
    drawers.delete(where={"wing": "beta"})
    assert drawers.count() == 3


# ── Through the MCP tools ─────────────────────────────────────────────


def test_status_and_list_wings_do_not_recount_after_mcp_writes(monkeypatch, taxonomy, full_counts):
    from mempalace import mcp_server

    before = mcp_server.tool_status()["total_drawers"]
    filed = mcp_server.tool_add_drawer("alpha", "x", "A drawer filed through the MCP tool.")
    assert filed["success"], filed
    assert mcp_server.tool_diary_write("tester", "Wrote a diary entry.")["success"]
    status = mcp_server.tool_status()
    assert status["total_drawers"] == before + 2
    assert mcp_server.tool_list_wings()["wings"] == status["wings"]
    assert status["wings"]["alpha"] == 3

    assert mcp_server.tool_delete_drawer(filed["drawer_id"])["success"]
    assert mcp_server.tool_status()["total_drawers"] == before + 1
    taxonomy()
    assert full_counts == []
