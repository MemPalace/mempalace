"""A transcript already filed in one wing is not filed again in another by default.

The save hooks file each session under its project's wing; a backfill of
``~/.claude/projects/`` without ``--wing`` has another default wing. Whichever
runs first, and after ``wings split``, one session has one set of drawers.
"""

import json
from collections import Counter
from pathlib import Path

import pytest

from mempalace import convo_miner, palace as palace_module
from mempalace.metadata_types import is_bookkeeping
from mempalace.palace import get_collection
from mempalace.revisions import load_drawer_revisions
from mempalace.wing_split import apply_split, plan_split

MODES = ["exchange", "general"]


class Sessions:
    """A Claude Code projects folder and the palace it is mined into."""

    def __init__(self, root):
        self.root = root
        self.projects = root / ".claude" / "projects"
        self.palace = str(root / "palace")

    def write(self, project, first, last, session="s1"):
        path = self.projects / f"-Users-me-dev-{project}" / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as out:
            for i in range(first, last):
                for role, text in (
                    ("user", f"Question {i}: which pump did we decide on for loop {i}?"),
                    ("assistant", f"Answer {i}: we decided to use the {i + 3} bar pump here."),
                ):
                    message = {"role": role, "content": text}
                    out.write(json.dumps({"type": role, "message": message}) + "\n")
        return path

    def hook(self, path, wing, **kwargs):
        """What a save hook runs for one session."""
        convo_miner.mine_convos(str(path), self.palace, wing=wing, keep_wing=True, **kwargs)

    def backfill(self, **kwargs):
        """``mempalace mine ~/.claude/projects/ --mode convos``"""
        convo_miner.mine_convos(str(self.projects), self.palace, **kwargs)

    def rows(self):
        got = get_collection(self.palace).get(include=["documents", "metadatas"])
        return [
            (drawer_id, doc, meta)
            for drawer_id, doc, meta in zip(got["ids"], got["documents"], got["metadatas"])
            if not is_bookkeeping(meta, drawer_id)
        ]

    def wings(self):
        return dict(Counter(meta["wing"] for _, _, meta in self.rows()))

    def assert_no_text_twice(self):
        texts = [(meta["source_file"], doc) for _, doc, meta in self.rows()]
        assert len(texts) == len(set(texts))


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    return Sessions(tmp_path)


@pytest.fixture(params=["scoped", "scan"])
def lookup(request, monkeypatch):
    """Both ways the bulk skip check reads the palace: few files, and many."""
    if request.param == "scan":
        monkeypatch.setattr(palace_module, "_PREFETCH_SCOPE_THRESHOLD", 0)


def _split(sessions, wing="wing_api"):
    col = get_collection(sessions.palace)
    plan = plan_split(col, wing, [wing])
    return apply_split(col, plan)


@pytest.mark.parametrize("mode", MODES)
def test_backfill_leaves_a_hook_saved_session_in_its_wing(sessions, lookup, mode, capsys):
    path = sessions.write("alpha", 0, 5)
    sessions.hook(path, "alpha", extract_mode=mode)
    before = sessions.rows()
    assert sessions.wings() == {"alpha": len(before)}
    capsys.readouterr()

    sessions.backfill(extract_mode=mode, dry_run=True)
    assert "Files skipped (already filed): 1" in capsys.readouterr().out
    sessions.backfill(extract_mode=mode)
    assert "Files skipped (already filed): 1" in capsys.readouterr().out
    assert sessions.rows() == before


@pytest.mark.parametrize("mode", MODES)
def test_backfill_files_growth_where_the_session_is(sessions, lookup, mode, capsys, monkeypatch):
    path = sessions.write("alpha", 0, 5)
    sessions.hook(path, "alpha", extract_mode=mode)
    filed = {drawer_id for drawer_id, _, _ in sessions.rows()}
    sessions.write("alpha", 5, 8)
    sessions.write("beta", 20, 22, "s2")
    capsys.readouterr()

    sessions.backfill(extract_mode=mode, dry_run=True)
    dry_run_lines = [line for line in capsys.readouterr().out.splitlines() if "[DRY RUN]" in line]
    by_file = {line.split("[DRY RUN] ", 1)[1].split(" -> ", 1)[0]: line for line in dry_run_lines}
    assert len(dry_run_lines) == 2
    assert {name: line.endswith(" -> alpha") for name, line in by_file.items()} == {
        "s1.jsonl": True,
        "s2.jsonl": False,
    }
    assert {drawer_id for drawer_id, _, _ in sessions.rows()} == filed

    hallways = []
    monkeypatch.setattr(
        convo_miner,
        "_compute_hallways_for_wing_safe",
        lambda wing, col, filed, config=None: hallways.append((wing, filed > 0)),
    )
    sessions.backfill(extract_mode=mode)
    assert set(sessions.wings()) == {"alpha", "wing_api"}
    by_wing = {meta["source_file"]: meta["wing"] for _, _, meta in sessions.rows()}
    assert by_wing[str(path)] == "alpha"
    sessions.assert_no_text_twice()
    assert any("Answer 7" in doc for _, doc, _ in sessions.rows())
    assert sorted(hallways) == [("alpha", True), ("wing_api", True)]

    after = sessions.rows()
    capsys.readouterr()
    sessions.backfill(extract_mode=mode)
    assert "Files skipped (already filed): 2" in capsys.readouterr().out
    assert sessions.rows() == after


@pytest.mark.parametrize("mode", MODES)
def test_hook_files_growth_where_a_backfill_put_the_session(sessions, mode):
    path = sessions.write("alpha", 0, 5)
    sessions.backfill(extract_mode=mode)
    sessions.write("alpha", 5, 8)
    sessions.hook(path, "alpha", extract_mode=mode)
    assert set(sessions.wings()) == {"wing_api"}
    sessions.backfill(extract_mode=mode)
    assert set(sessions.wings()) == {"wing_api"}
    sessions.assert_no_text_twice()
    assert any("Answer 7" in doc for _, doc, _ in sessions.rows())


def test_hook_files_a_new_session_under_its_project(sessions):
    sessions.hook(sessions.write("alpha", 0, 3), "alpha")
    assert sessions.wings() == {"alpha": 3}


@pytest.mark.parametrize("mode", MODES)
def test_backfill_after_wings_split_grows_the_split_wings(sessions, lookup, mode, capsys):
    path = sessions.write("alpha", 0, 5)
    sessions.write("beta", 20, 24, "s2")
    sessions.backfill(extract_mode=mode)
    _split(sessions)
    split = sessions.rows()
    assert set(sessions.wings()) == {"alpha", "beta"}

    capsys.readouterr()
    sessions.backfill(extract_mode=mode)
    assert "Files skipped (already filed): 2" in capsys.readouterr().out
    assert sessions.rows() == split

    sessions.write("alpha", 5, 8)
    sessions.backfill(extract_mode=mode)
    assert set(sessions.wings()) == {"alpha", "beta"}
    sessions.assert_no_text_twice()
    after = {drawer_id: (doc, meta) for drawer_id, doc, meta in sessions.rows()}
    # The exchanges that were there keep their drawers, ids included.
    for drawer_id, doc, meta in split:
        assert after[drawer_id] == (doc, meta)
    assert load_drawer_revisions(sessions.palace) == []

    sessions.write("alpha", 8, 9)
    sessions.hook(path, "alpha", extract_mode=mode)
    assert set(sessions.wings()) == {"alpha", "beta"}
    sessions.assert_no_text_twice()


def test_an_explicit_wing_still_gets_its_own_copy(sessions):
    path = sessions.write("alpha", 0, 5)
    sessions.hook(path, "alpha")
    alpha = sessions.rows()
    convo_miner.mine_convos(str(path), sessions.palace, wing="beta")
    assert sessions.wings() == {"alpha": 5, "beta": 5}

    # Without a wing, the session belongs to the wing it was first filed in.
    sessions.write("alpha", 5, 7)
    sessions.backfill()
    assert sessions.wings() == {"alpha": 7, "beta": 5}
    rows = {drawer_id: doc for drawer_id, doc, _ in sessions.rows()}
    assert all(rows[drawer_id] == doc for drawer_id, doc, _ in alpha)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("grown", [False, True])
def test_a_palace_from_the_last_release_keeps_its_wings(sessions, lookup, mode, grown):
    """3.12 wrote neither a registry row for a file with drawers nor a fingerprint."""
    path = sessions.write("alpha", 0, 5)
    sessions.hook(path, "alpha", extract_mode=mode)
    col = get_collection(sessions.palace)
    rows = col.get(include=["metadatas"])
    col.delete(ids=[i for i, m in zip(rows["ids"], rows["metadatas"]) if is_bookkeeping(m, i)])
    kept = [drawer_id for drawer_id, _, _ in sessions.rows()]
    col.update(ids=kept, metadatas=[{"source_fingerprint": None} for _ in kept])
    if grown:
        sessions.write("alpha", 5, 8)

    sessions.backfill(extract_mode=mode)
    assert set(sessions.wings()) == {"alpha"}
    sessions.assert_no_text_twice()
    assert set(kept) <= {drawer_id for drawer_id, _, _ in sessions.rows()}
    assert load_drawer_revisions(sessions.palace) == []


def test_the_other_extract_mode_has_its_own_wing(sessions):
    path = sessions.write("alpha", 0, 5)
    sessions.hook(path, "alpha")
    sessions.backfill(extract_mode="general")
    modes = {(meta["wing"], meta["extract_mode"]) for _, _, meta in sessions.rows()}
    assert modes == {("alpha", "exchange"), ("wing_api", "general")}
    before = sessions.rows()
    sessions.backfill()
    assert sessions.rows() == before


@pytest.mark.parametrize("after_split", [False, True])
@pytest.mark.parametrize("write", [1, 2])
def test_a_crash_while_filing_growth_loses_nothing(sessions, monkeypatch, after_split, write):
    """Stop the re-file after its new drawers, and before its registry row."""
    path = sessions.write("alpha", 0, 5)
    if after_split:
        sessions.backfill()
        _split(sessions)
    else:
        sessions.hook(path, "alpha")
    before = {drawer_id: doc for drawer_id, doc, _ in sessions.rows()}
    sessions.write("alpha", 5, 8)

    real, calls = palace_module._upsert, []

    def crash(collection, rows, embeddings=None):
        if rows:
            calls.append(rows)
            if len(calls) == write:
                raise KeyboardInterrupt
        return real(collection, rows, embeddings)

    with monkeypatch.context() as crashing:
        crashing.setattr(palace_module, "_upsert", crash)
        with pytest.raises(KeyboardInterrupt):
            sessions.backfill()
    stored = {drawer_id: doc for drawer_id, doc, _ in sessions.rows()}
    assert before.items() <= stored.items()

    sessions.backfill()
    assert sessions.wings() == {"alpha": 8}
    sessions.assert_no_text_twice()


def test_a_session_filed_during_the_backfill_is_not_filed_again(sessions, monkeypatch):
    """The hub lets a hook's mine run between two files of a long backfill."""
    path = sessions.write("alpha", 0, 5)

    def serve_one_request():
        monkeypatch.setattr(convo_miner, "mine_yield_point", lambda: False)
        sessions.hook(path, "alpha")
        return True

    monkeypatch.setattr(convo_miner, "mine_yield_point", serve_one_request)
    sessions.backfill()
    assert sessions.wings() == {"alpha": 5}


def test_a_transcript_without_text_keeps_its_registry_row_wing(sessions, capsys):
    """Its registry row is all a file without chunks has, and there is only one."""
    path = sessions.write("alpha", 0, 0)
    path.write_text("  \n\n", encoding="utf-8")
    sessions.backfill()
    sessions.hook(path, "alpha")
    capsys.readouterr()
    sessions.backfill()
    assert "Files skipped (already filed): 1" in capsys.readouterr().out
    assert sessions.rows() == []

    sessions.write("alpha", 0, 3)
    sessions.hook(path, "alpha")
    assert sessions.wings() == {"wing_api": 3}


def test_filed_wing_prefers_the_registry_row_while_its_wing_has_drawers():
    def wing(*rows):
        tally = palace_module._FiledWings()
        for wing, mode in rows:
            tally.absorb("s.jsonl", {"wing": wing, "ingest_mode": mode})
        return tally.wings().get("s.jsonl")

    assert wing(("b", "convos"), ("b", "convos"), ("a", "convos"), ("a", "registry")) == "a"
    assert wing(("b", "convos"), ("a", "registry")) == "b"
    assert wing(("a", "registry")) == "a"
    assert wing(("a", "registry"), ("b", "registry"), ("b", "convos")) == "b"
    assert wing(("a", "convos"), ("b", "convos"), ("b", "convos")) == "b"
    # Rows another producer filed for the same path do not place the transcript.
    assert wing(("notes", None), ("notes", "sweep")) is None


def test_scan_convos_returns_deterministic_order_on_unsorted_os_walk(tmp_path, monkeypatch):
    """scan_convos sorts directories in-place and filenames before recursing."""
    beta = tmp_path / "-Users-me-dev-beta"
    alpha = tmp_path / "-Users-me-dev-alpha"
    nested_b = alpha / "sub_b"
    nested_a = alpha / "sub_a"
    for directory in (beta, nested_b, nested_a):
        directory.mkdir(parents=True)

    f_root_z = tmp_path / "z_root.jsonl"
    f_root_a = tmp_path / "a_root.jsonl"
    f_alpha_z = alpha / "s9.jsonl"
    f_alpha_a = alpha / "s1.jsonl"
    f_nested_b = nested_b / "nb.jsonl"
    f_nested_a = nested_a / "na.jsonl"
    f_beta_z = beta / "s2.jsonl"
    f_beta_a = beta / "s0.jsonl"
    for path in (
        f_root_z,
        f_root_a,
        f_alpha_z,
        f_alpha_a,
        f_nested_b,
        f_nested_a,
        f_beta_z,
        f_beta_a,
    ):
        path.write_text("{}\n", encoding="utf-8")

    def reverse_walk(top):
        entries = list(Path(top).iterdir())
        dirs = sorted((e.name for e in entries if e.is_dir()), reverse=True)
        files = sorted((e.name for e in entries if not e.is_dir()), reverse=True)
        yield str(top), dirs, files
        for dirname in dirs:
            yield from reverse_walk(Path(top) / dirname)

    monkeypatch.setattr(convo_miner.os, "walk", reverse_walk)

    assert convo_miner.scan_convos(str(tmp_path)) == [
        p.resolve()
        for p in (
            f_root_a,
            f_root_z,
            f_alpha_a,
            f_alpha_z,
            f_nested_a,
            f_nested_b,
            f_beta_a,
            f_beta_z,
        )
    ]
