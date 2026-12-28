"""Drawer expiry (#3091): the policy, every reader that applies it, and purge."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from _mcp_server_helpers import _patch_mcp_server

from mempalace.config import MempalaceConfig
from mempalace.expiry import Expiry, expiry_after, validate_ttl_days
from mempalace.expiry_purge import purge_expired
from mempalace.palace import get_collection

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
MINED = {"normalize_version": 2, "chunk_total": 1, "source_mtime": 1.0}
MANUAL = {"id_recipe": "v3"}


def _ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


@pytest.fixture
def configure(monkeypatch):
    def _set(**settings):
        monkeypatch.setattr(MempalaceConfig, "expiry", property(lambda self: settings))

    return _set


@pytest.fixture
def server(monkeypatch, config, collection, kg):
    from mempalace import mcp_server

    _patch_mcp_server(monkeypatch, config, kg)
    return mcp_server


def _seed(col, rows):
    col.add(
        ids=[r[0] for r in rows],
        documents=[r[1] for r in rows],
        metadatas=[{"wing": "w", "room": "r", "filed_at": _ago(1), **r[2]} for r in rows],
    )


def _live_ids(palace_path):
    from mempalace.metadata_types import is_bookkeeping

    got = get_collection(palace_path, create=False).get(include=["metadatas"])
    return {i for i, m in zip(got["ids"], got["metadatas"]) if not is_bookkeeping(m, i)}


# ── Policy ───────────────────────────────────────────────────────────


def test_nothing_expires_by_default():
    expiry = Expiry(now=NOW)
    assert not expiry.configured
    assert not expiry.is_expired({"filed_at": "1999-01-01T00:00:00+00:00", **MINED})
    assert not expiry.is_expired(None)


@pytest.mark.parametrize("offset, expired", [(-1, False), (0, True), (1, True)])
def test_boundary_is_half_open(offset, expired):
    now = NOW + timedelta(microseconds=offset)
    own = {"expires_at": NOW.isoformat()}
    mined = {"filed_at": (NOW - timedelta(days=30)).isoformat(), **MINED}
    assert Expiry(now=now).is_expired(own) is expired
    assert Expiry(30, now=now).is_expired(mined) is expired


def test_ttl_counts_days_across_a_leap_day():
    filed = datetime(2028, 2, 28, 12, 0, tzinfo=timezone.utc)
    assert expiry_after(filed, 1) == datetime(2028, 2, 29, 12, 0, tzinfo=timezone.utc)
    assert expiry_after(filed, 2) == datetime(2028, 3, 1, 12, 0, tzinfo=timezone.utc)


def test_ttl_counts_from_filing_not_authorship():
    meta = {"authored_at": "2020-01-01T00:00:00+00:00", "filed_at": NOW.isoformat(), **MINED}
    assert not Expiry(30, now=NOW).is_expired(meta)


def test_offsets_compare_as_instants():
    meta = {"expires_at": "2026-06-01T14:00:00+02:00"}
    assert Expiry(now=NOW).is_expired(meta)
    assert not Expiry(now=NOW - timedelta(seconds=1)).is_expired(meta)


@pytest.mark.parametrize("filed_at", [None, "", "yesterday"])
def test_unknown_age_never_expires(filed_at):
    assert not Expiry(1, {"w": 1}, now=NOW).is_expired({"wing": "w", "filed_at": filed_at})


def test_ttl_past_the_calendar_never_expires():
    assert expiry_after(NOW, 1e9) is None
    assert not Expiry(1e9, now=NOW).is_expired({"filed_at": NOW.isoformat(), **MINED})


@pytest.mark.parametrize(
    "meta, expired",
    [
        (MINED, True),
        ({"ingest_mode": "convos"}, True),
        ({"ingest_mode": "sweep"}, True),
        ({"ingest_mode": "extract"}, True),
        (MANUAL, False),
        ({"type": "diary_entry"}, False),
        ({"source_session": "daily_diary"}, False),
        ({"adapter_name": "git"}, False),
        ({}, False),
        # A user rewrote the text, so it is no longer the miner's.
        ({**MINED, "rewritten_at": "2026-01-02"}, False),
    ],
)
def test_mined_ttl_covers_only_mined_drawers(meta, expired):
    old = {"filed_at": "2026-01-01T00:00:00+00:00", **meta}
    assert Expiry(30, now=NOW).is_expired(old) is expired


def test_precedence_drawer_then_wing_then_mined(configure):
    configure(mined_days=30, wings={"keep": None, "zero": 0, "scratch": 1})
    expiry = Expiry.load(now=NOW)
    old = {"filed_at": "2026-01-01T00:00:00+00:00"}
    assert not expiry.is_expired({**old, **MINED, "wing": "keep"})
    assert not expiry.is_expired({**old, **MINED, "wing": "zero"})
    assert expiry.is_expired({**old, **MANUAL, "wing": "scratch"})
    assert expiry.is_expired({**old, **MANUAL, "wing": "wing_scratch"})  # older spelling
    assert expiry.is_expired({**old, "wing": "keep", "expires_at": "2026-02-01"})
    assert not expiry.is_expired({**old, "wing": "scratch", "expires_at": "2027-01-01"})


@pytest.mark.parametrize("bad", ["soon", -5, True, [], "nan"])
def test_unusable_setting_keeps_drawers_and_says_so(configure, caplog, bad):
    configure(mined_days=bad, wings={"w": bad})
    expiry = Expiry.load()
    assert not expiry.configured
    assert "expiry.mined_days" in caplog.text and "expiry.wings.w" in caplog.text


def test_settings_come_from_config_json(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"expiry": {"mined_days": 180}}))
    assert MempalaceConfig(config_dir=tmp_path).expiry == {"mined_days": 180}
    (tmp_path / "config.json").write_text(json.dumps({"expiry": 180}))
    assert MempalaceConfig(config_dir=tmp_path).expiry == {}


@pytest.mark.parametrize("bad", [0, -1, "x", True, float("inf")])
def test_validate_ttl_days_rejects(bad):
    with pytest.raises(ValueError, match="ttl_days"):
        validate_ttl_days(bad)


# ── Readers ──────────────────────────────────────────────────────────

ROWS = [
    ("old", "the lamp is in the green room", {"expires_at": _ago(1)}),
    ("new", "the lamp is in the blue room", {}),
]


@pytest.mark.parametrize("strategy", ["vector", "union", "lexical"])
def test_search_hides_expired_unless_asked(palace_path, collection, strategy):
    from mempalace.searcher import search_memories

    _seed(collection, ROWS)

    def ids(**kw):
        result = search_memories("lamp room", palace_path, candidate_strategy=strategy, **kw)
        return {hit["drawer_id"]: hit for hit in result["results"]}

    assert set(ids()) == {"new"}
    everything = ids(include_expired=True)
    assert set(everything) == {"old", "new"}
    assert everything["old"]["expired"] is True
    assert "expired" not in everything["new"] and "expires_at" not in everything["new"]


def test_keyword_fallback_hides_expired(palace_path, collection):
    from mempalace.searcher import search_memories

    _seed(collection, ROWS)
    found = search_memories("lamp room", palace_path, vector_disabled=True)["results"]
    assert [hit["drawer_id"] for hit in found] == ["new"]
    found = search_memories("lamp room", palace_path, vector_disabled=True, include_expired=True)
    assert {hit["drawer_id"] for hit in found["results"]} == {"old", "new"}


@pytest.mark.parametrize("strategy", ["vector", "lexical"])
def test_expired_drawers_do_not_crowd_out_live_ones(palace_path, collection, strategy):
    from mempalace.searcher import search_memories

    crowd = [
        (f"old{i}", f"lamp {chr(97 + i % 26) * 4} shelf{i}", {"expires_at": _ago(1)})
        for i in range(60)
    ]
    _seed(collection, [*crowd, ("new", "a lamp stands beside the window in the hall", {})])
    found = search_memories("lamp", palace_path, n_results=2, candidate_strategy=strategy)
    assert [hit["drawer_id"] for hit in found["results"]] == ["new"]


def test_configured_ttl_covers_drawers_already_filed(palace_path, collection, configure):
    from mempalace.searcher import search_memories

    _seed(collection, [("m", "the lamp is green", {**MINED, "filed_at": _ago(40)})])
    assert search_memories("lamp", palace_path)["results"]
    configure(mined_days=30)
    assert not search_memories("lamp", palace_path)["results"]
    configure(mined_days=60)
    assert "expires_at" in search_memories("lamp", palace_path)["results"][0]


def test_cli_search_hides_expired_unless_asked(palace_path, collection, capsys):
    from mempalace.searcher import search

    _seed(collection, ROWS)
    search("lamp room", palace_path)
    out = capsys.readouterr().out
    assert "blue" in out and "green" not in out
    search("lamp room", palace_path, include_expired=True)
    out = capsys.readouterr().out
    assert "green" in out and "Expired:" in out


def test_wake_up_hides_expired(palace_path, collection, configure):
    from mempalace.layers import Layer1, Layer2, Layer3

    _seed(collection, [*ROWS, ("m", "a mined purple lamp", {**MINED, "filed_at": _ago(40)})])
    configure(mined_days=30)
    for text in (
        Layer1(palace_path=palace_path).generate(),
        Layer2(palace_path=palace_path).retrieve(wing="w"),
        Layer3(palace_path=palace_path).search("lamp"),
    ):
        assert "blue" in text and "green" not in text and "purple" not in text


@pytest.mark.parametrize("sort", ["storage", "recent"])
def test_list_drawers_hides_expired(server, collection, configure, sort):
    _seed(collection, [*ROWS, ("m", "mined", {**MINED, "filed_at": _ago(40)})])
    listed = server.tool_list_drawers(sort=sort)
    assert {d["drawer_id"] for d in listed["drawers"]} == {"new", "m"}
    assert listed["total"] == 2
    configure(mined_days=30)
    listed = server.tool_list_drawers(sort=sort)
    assert [d["drawer_id"] for d in listed["drawers"]] == ["new"]
    assert listed["total"] == 1


@pytest.mark.parametrize("sqlite", [True, False])
def test_diary_read_applies_a_wing_ttl(server, collection, configure, monkeypatch, sqlite):
    diary = {"room": "diary", "agent": "ada", "type": "diary_entry"}
    _seed(
        collection,
        [
            ("d1", "old entry", {**diary, "filed_at": _ago(40)}),
            ("d2", "new entry", {**diary, "filed_at": _ago(2)}),
        ],
    )
    if not sqlite:
        monkeypatch.setattr(server, "_sqlite_diary_read", lambda *a, **k: None)
    assert server.tool_diary_read("ada")["total"] == 2
    configure(mined_days=30)
    assert server.tool_diary_read("ada")["total"] == 2  # diaries are curated
    configure(wings={"w": 30})
    read = server.tool_diary_read("ada")
    assert [e["content"] for e in read["entries"]] == ["new entry"]
    assert read["total"] == 1


def test_mcp_search_include_expired(server, collection):
    _seed(collection, ROWS)
    assert len(server.tool_search("lamp room")["results"]) == 1
    assert len(server.tool_search("lamp room", include_expired=True)["results"]) == 2
    assert "include_expired" in server.TOOLS["mempalace_search"]["input_schema"]["properties"]


# ── add_drawer ───────────────────────────────────────────────────────


def test_add_drawer_ttl(server, collection):
    added = server.tool_add_drawer("w", "r", "temporary note", ttl_days=2)
    assert added["success"]
    meta = collection.get(ids=[added["drawer_id"]])["metadatas"][0]
    lifetime = datetime.fromisoformat(meta["expires_at"]) - datetime.fromisoformat(meta["filed_at"])
    assert lifetime == timedelta(days=2)
    assert added["expires_at"] == meta["expires_at"]
    refused = server.tool_add_drawer("w", "r", "x", ttl_days=0)
    assert not refused["success"] and "ttl_days" in refused["error"]


@pytest.mark.parametrize("size", [40, 5000])
def test_filing_expired_text_again_revives_it(server, collection, size):
    content = ("lamp " * size)[:size].strip()
    first = server.tool_add_drawer("w", "r", content, ttl_days=1)
    assert server.tool_add_drawer("w", "r", content)["reason"] == "already_exists"

    rows = collection.get(include=["metadatas"])
    collection.update(
        ids=rows["ids"], metadatas=[{**m, "expires_at": _ago(1)} for m in rows["metadatas"]]
    )
    assert not server.tool_search("lamp")["results"]
    assert not server.tool_check_duplicate(content[:800])["is_duplicate"]

    again = server.tool_add_drawer("w", "r", content)
    assert again["success"] and "reason" not in again
    assert again["drawer_id"] == first["drawer_id"]
    assert server.tool_search("lamp")["results"]
    assert server.tool_get_drawer(again["drawer_id"])["content"] == content


# ── Purge ────────────────────────────────────────────────────────────


def test_purge_previews_then_deletes(palace_path, collection):
    _seed(collection, [*ROWS, ("other", "elsewhere", {"wing": "x", "expires_at": _ago(1)})])
    report = purge_expired(palace_path)
    assert (report["expired"], report["removed_drawers"], report["dry_run"]) == (2, 0, True)
    assert _live_ids(palace_path) == {"old", "new", "other"}

    logged = []
    report = purge_expired(
        palace_path, wing="w", dry_run=False, wal_log=lambda op, p: logged.append((op, p))
    )
    assert report["removed_drawers"] == 1 and report["by_wing"] == {"w": 1}
    assert _live_ids(palace_path) == {"new", "other"}
    assert logged == [("purge_expired", {"drawer_ids": ["old"]})]


def test_purge_refuses_while_another_writer_holds_the_palace(palace_path, collection, monkeypatch):
    from mempalace import expiry_purge
    from mempalace.palace import MineAlreadyRunning

    def held(path):
        raise MineAlreadyRunning("held")

    monkeypatch.setattr(expiry_purge, "mine_palace_lock", held)
    with pytest.raises(MineAlreadyRunning):
        purge_expired(palace_path, dry_run=False)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "mempalace.yaml").write_text("wing: proj\nrooms:\n  - name: general\n")
    (root / "notes.md").write_text("The lamp is in the green room.\n" * 80)
    return root


def _future(days, mined_days=30):
    return Expiry(mined_days, now=datetime.now(timezone.utc) + timedelta(days=days))


def _mine_project(root, palace):
    from mempalace.miner import mine

    mine(str(root), palace)


def _mine_convos(root, palace, **kw):
    from mempalace.convo_miner import mine_convos

    mine_convos(str(root), palace, **kw)


def test_purged_project_file_is_not_mined_again_until_it_changes(project, palace_path):
    _mine_project(project, palace_path)
    before = _live_ids(palace_path)
    assert len(before) > 1

    report = purge_expired(palace_path, dry_run=False, expiry=_future(31))
    assert report["removed_drawers"] == len(before)
    assert _live_ids(palace_path) == set()

    _mine_project(project, palace_path)
    assert _live_ids(palace_path) == set()

    note = project / "notes.md"
    note.write_text("The lamp moved to the blue room.\n" * 80)
    os.utime(note, (2e9, 2e9))
    _mine_project(project, palace_path)
    assert _live_ids(palace_path)


@pytest.mark.parametrize("wings", [(None,), ("a", "b")])
def test_purged_transcript_is_not_mined_again(tmp_path, palace_path, wings):
    chats = tmp_path / "chats"
    chats.mkdir()
    talk = "\n".join(
        f"> Where is lamp {i}?\nLamp {i} is in the green room today.\n" for i in range(6)
    )
    (chats / "a.txt").write_text(talk)

    for wing in wings:
        _mine_convos(chats, palace_path, wing=wing)
    assert _live_ids(palace_path)
    purge_expired(palace_path, dry_run=False, expiry=_future(31))
    assert _live_ids(palace_path) == set()

    for wing in wings:
        _mine_convos(chats, palace_path, wing=wing)
    assert _live_ids(palace_path) == set()


def test_partly_expired_file_is_held(project, palace_path):
    _mine_project(project, palace_path)
    col = get_collection(palace_path, create=False)
    rows = col.get(include=["metadatas"])
    first = rows["ids"][0]
    col.update(ids=[first], metadatas=[{**rows["metadatas"][0], "expires_at": _ago(1)}])

    report = purge_expired(palace_path, dry_run=False, expiry=Expiry())
    assert (report["expired"], report["held"], report["removed_drawers"]) == (1, 1, 0)
    assert first in _live_ids(palace_path)


def test_purged_session_is_not_swept_again(tmp_path, palace_path):
    from mempalace.sweeper import sweep

    def message(n, stamp):
        content = {"role": "user", "content": f"message number {n}"}
        return json.dumps(
            {
                "type": "user",
                "timestamp": stamp,
                "sessionId": "s",
                "uuid": f"u{n}",
                "message": content,
            }
        )

    transcript = tmp_path / "s.jsonl"
    # Two messages share the newest timestamp, the boundary a sweep retries.
    lines = [message(1, "2026-04-18T10:00:00Z")]
    lines += [message(n, "2026-04-18T10:00:05Z") for n in (2, 3)]
    transcript.write_text("\n".join(lines) + "\n")
    assert sweep(str(transcript), palace_path)["drawers_added"] == 3

    purge_expired(palace_path, dry_run=False, expiry=_future(31))
    assert sweep(str(transcript), palace_path)["drawers_added"] == 0

    transcript.write_text("\n".join([*lines, message(4, "2026-04-18T10:00:09Z")]) + "\n")
    assert sweep(str(transcript), palace_path)["drawers_added"] == 1
    assert _live_ids(palace_path) == {"sweep_s_u4"}


def test_purge_expired_command(palace_path, collection, monkeypatch, capsys):
    from mempalace.cli import main

    _seed(collection, ROWS)
    command = ["mempalace", "--palace", palace_path, "purge-expired"]
    monkeypatch.setattr(sys, "argv", command)
    main()
    assert "1 drawers would be deleted" in capsys.readouterr().out
    assert _live_ids(palace_path) == {"old", "new"}

    monkeypatch.setattr(sys, "argv", [*command, "--apply"])
    main()
    assert "Deleted 1 drawers" in capsys.readouterr().out
    assert _live_ids(palace_path) == {"new"}

    monkeypatch.setattr(sys, "argv", command)
    main()
    assert "Nothing to delete" in capsys.readouterr().out


def test_include_expired_search_is_not_forwarded_to_a_hub():
    from argparse import Namespace

    from mempalace.cli import _search_args_forwardable

    args = Namespace(query="lamp", results=5, wing=None, room=None, backend=None)
    assert _search_args_forwardable(args)
    args.include_expired = True
    assert not _search_args_forwardable(args)
