"""Tests for mempalace.rooms — closed room sets: propose (LLM) and apply (embedding decider)."""

import json
import os
from argparse import Namespace

import pytest

from mempalace.config import MempalaceConfig
from mempalace.rooms import (
    EmbeddingRoomDecider,
    RoomSet,
    RoomSpec,
    apply_plan,
    load_room_set,
    plan_rooms,
    propose_rooms,
    sample_drawers,
    save_room_set,
    slugify_room,
)


class FakeCollection:
    """Enough of the collection contract for rooms: paged get(where=), get(ids=), update()."""

    def __init__(self, rows):
        self.rows = {r["id"]: dict(r) for r in rows}
        self.updates = []

    def get(self, *, ids=None, where=None, limit=None, offset=None, include=None):
        include = include or []
        if ids is not None:
            picked = [self.rows[i] for i in ids if i in self.rows]
        else:
            picked = [
                r
                for r in self.rows.values()
                if not where or all(r["meta"].get(k) == v for k, v in where.items())
            ]
            picked = picked[offset or 0 :]
            if limit is not None:
                picked = picked[:limit]
        out = {"ids": [r["id"] for r in picked]}
        if "metadatas" in include:
            out["metadatas"] = [r["meta"] for r in picked]
        if "documents" in include:
            out["documents"] = [r.get("doc", "") for r in picked]
        if "embeddings" in include:
            out["embeddings"] = [r.get("emb") for r in picked]
        return out

    def update(self, *, ids, metadatas=None, documents=None, embeddings=None):
        self.updates.append((list(ids), list(metadatas)))
        for i, m in zip(ids, metadatas):
            self.rows[i]["meta"].update(m)


class FakeEmbed:
    """Two-dimensional 'embedder': 'release' text → x axis, 'bug' text → y axis."""

    def __call__(self, texts):
        out = []
        for t in texts:
            t = t.lower()
            out.append([1.0 if "release" in t else 0.0, 1.0 if "bug" in t else 0.0])
        return out


class FakeProvider:
    name = "fake"
    model = "m"

    def __init__(self, text, follow_up=None):
        self.text = text
        self.follow_up = follow_up
        self.calls = []

    def classify(self, system, user, json_mode=True, think=None):
        self.calls.append((system, user))
        text = self.text if len(self.calls) == 1 else (self.follow_up or "{}")
        return type("R", (), {"text": text})()

    def check_available(self):
        return True, "ok"

    @property
    def is_external_service(self):
        return False


def _rows():
    return [
        {
            "id": "r1",
            "meta": {"wing": "w", "room": "technical"},
            "doc": "cut the release",
            "emb": [1.0, 0.0],
        },
        {
            "id": "r2",
            "meta": {"wing": "w", "room": "releases"},
            "doc": "release notes",
            "emb": [0.9, 0.1],
        },
        {
            "id": "r3",
            "meta": {"wing": "w", "room": "technical"},
            "doc": "fix the bug",
            "emb": [0.0, 1.0],
        },
        {
            "id": "r4",
            "meta": {"wing": "w", "room": "general"},
            "doc": "weather chat",
            "emb": [0.2, 0.2],
        },
        {"id": "r5", "meta": {"wing": "w", "room": "general"}, "doc": "no vector", "emb": None},
        {
            "id": "x1",
            "meta": {"wing": "other", "room": "technical"},
            "doc": "other wing",
            "emb": [1.0, 0.0],
        },
    ]


# ── room set ──


def test_slugify_room():
    assert slugify_room("Release Process") == "release-process"
    assert slugify_room("  Bugs & Fixes!! ") == "bugs-fixes"
    assert slugify_room("Release 3.6.0") == "release-3.6.0"
    assert slugify_room("..odd..") == "odd"


def test_room_set_round_trip_and_validation(tmp_path):
    cfg = MempalaceConfig(palace_path=str(tmp_path))
    rs = RoomSet(wing="w", rooms=[RoomSpec("releases", "Release work", ["tag"])])
    path = save_room_set(cfg, rs)
    assert path == str(tmp_path / "rooms" / "w.json")
    loaded = load_room_set(cfg, "w")
    assert loaded.names() == ["releases"]
    assert loaded.rooms[0].keywords == ["tag"]
    with pytest.raises(ValueError):
        RoomSet.from_dict({"wing": "w", "rooms": []})
    with pytest.raises(ValueError):
        RoomSet.from_dict(
            {
                "wing": "w",
                "rooms": [{"name": "a", "description": ""}, {"name": "A", "description": ""}],
            }
        )


# ── sampling + propose ──


def test_sample_drawers_is_reproducible_and_wing_scoped():
    col = FakeCollection(_rows())
    a = sample_drawers(col, "w", n=3, seed=1)
    b = sample_drawers(col, "w", n=3, seed=1)
    assert [s["id"] for s in a] == [s["id"] for s in b]
    assert all(s["id"] != "x1" for s in a)
    assert all("excerpt" in s and s["room"] for s in a)
    assert sample_drawers(col, "missing") == []


def test_propose_rooms_parses_fenced_json_slugs_names_and_records_exemplars():
    provider = FakeProvider(
        '```json\n{"rooms": [{"name": "Release Process", "description": "cutting releases", '
        '"keywords": ["tag", "changelog"]}, {"name": "bug-fixes", "description": "fixing bugs"}], '
        '"assignments": [{"excerpt": 1, "room": "Release Process"}, {"excerpt": 2, "room": "bug-fixes"}, '
        '{"excerpt": 9, "room": "bug-fixes"}, {"excerpt": 1, "room": "nope"}]}\n```'
    )
    samples = sample_drawers(FakeCollection(_rows()), "w", n=2)
    rs = propose_rooms("w", samples, provider, max_rooms=5)
    assert rs.rooms[0].exemplars == [samples[0]["id"]]
    assert rs.rooms[1].exemplars == [samples[1]["id"]]  # out-of-range and unknown rooms ignored
    assert len(provider.calls) == 1  # inline assignments: no follow-up call


def test_propose_rooms_asks_again_when_inline_assignments_are_partial():
    # One valid label out of four samples is not enough to build centroids on.
    provider = FakeProvider(
        '{"rooms": [{"name": "releases", "description": "d"}, {"name": "bug-fixes", "description": "d"}], '
        '"assignments": [{"excerpt": 1, "room": "releases"}]}',
        follow_up='{"assignments": [{"excerpt": 1, "room": "releases"}, {"excerpt": 2, "room": "bug-fixes"}, '
        '{"excerpt": 3, "room": "bug-fixes"}, {"excerpt": 4, "room": "releases"}]}',
    )
    samples = sample_drawers(FakeCollection(_rows()), "w", n=4)
    rs = propose_rooms("w", samples, provider)
    assert len(provider.calls) == 2
    assert sum(len(r.exemplars) for r in rs.rooms) == len(samples)


def test_propose_rooms_asks_again_when_assignments_are_missing():
    provider = FakeProvider(
        '{"rooms": [{"name": "releases", "description": "d"}, {"name": "bug-fixes", "description": "d"}]}',
        follow_up='{"assignments": [{"excerpt": 1, "room": "bug-fixes"}, {"excerpt": 2, "room": "releases"}]}',
    )
    samples = sample_drawers(FakeCollection(_rows()), "w", n=2)
    rs = propose_rooms("w", samples, provider)
    assert len(provider.calls) == 2
    system, user = provider.calls[1]
    assert "never invent a room" in system
    assert "releases: d" in user and "excerpt 2" in user
    assert rs.rooms[0].exemplars == [samples[1]["id"]]
    assert rs.rooms[1].exemplars == [samples[0]["id"]]
    assert rs.names() == ["releases", "bug-fixes"]
    assert rs.proposed_by == "fake/m"
    assert rs.sample_size == 2
    system, user = provider.calls[0]
    assert "CLOSED set" in system
    assert "Wing: w" in user and "excerpt 1" in user


def test_propose_rooms_snaps_names_to_existing_spellings():
    from mempalace.rooms import existing_rooms, snap_to_existing

    provider = FakeProvider(
        '{"rooms": [{"name": "Release 3-6-0", "description": "d"}, {"name": "bug-fixes", "description": "d"}]}',
        follow_up='{"assignments": []}',
    )
    samples = sample_drawers(FakeCollection(_rows()), "w", n=1)
    rs = propose_rooms("w", samples, provider, existing=["release-3.6.0", "decisions"])
    assert rs.names() == ["release-3.6.0", "bug-fixes"]
    assert snap_to_existing(rs, ["Bug Fixes"]) == [("bug-fixes", "Bug Fixes")]
    assert existing_rooms(FakeCollection(_rows()), "w") == {
        "general": 2,
        "releases": 1,
        "technical": 2,
    }


def test_snap_to_existing_never_collapses_two_rooms_onto_one_name():
    from mempalace.rooms import RoomSet, RoomSpec, snap_to_existing

    rs = RoomSet(
        wing="w",
        rooms=[RoomSpec("release-3-6-0", "a"), RoomSpec("release_3_6_0", "b"), RoomSpec("x", "c")],
    )
    renames = snap_to_existing(rs, ["release-3.6.0"])
    assert renames == [("release-3-6-0", "release-3.6.0")]
    assert rs.names() == ["release-3.6.0", "release_3_6_0", "x"]
    RoomSet.from_dict(rs.to_dict())  # still a valid, unique set


def test_propose_rooms_rejects_empty_or_garbage():
    with pytest.raises(ValueError):
        propose_rooms("w", [], FakeProvider("{}"))
    with pytest.raises(ValueError):
        propose_rooms(
            "w", [{"id": "r1", "room": "", "excerpt": "x"}], FakeProvider("not json at all")
        )


# ── plan + apply ──


def _room_set():
    return RoomSet(
        wing="w",
        rooms=[
            RoomSpec("releases", "release work"),
            RoomSpec("bug-fixes", "bug reports and fixes"),
        ],
    )


def test_plan_rooms_only_touches_generic_rooms_by_default():
    rows = _rows()
    rows[0]["meta"]["room"] = "decisions"  # r1 filed by hand: must stay put
    col = FakeCollection(rows)
    plan = plan_rooms(col, "w", EmbeddingRoomDecider(_room_set(), FakeEmbed()), threshold=0.75)
    assert sorted(plan.changes) == [("r3", "technical", "bug-fixes")]
    assert plan.per_room["decisions"] == 1
    everything = plan_rooms(
        col, "w", EmbeddingRoomDecider(_room_set(), FakeEmbed()), threshold=0.75, from_rooms=None
    )
    assert ("r1", "decisions", "releases") in everything.changes


def test_plan_rooms_moves_kept_threshold_and_missing():
    col = FakeCollection(_rows())
    decider = EmbeddingRoomDecider(_room_set(), FakeEmbed())
    plan = plan_rooms(col, "w", decider, threshold=0.75, from_rooms=None)
    assert plan.total == 5
    # r1 → releases (moves), r2 already releases (kept), r3 → bug-fixes (moves),
    # r4 similarity 0.707 < 0.75 (kept in general), r5 has no vector (kept).
    assert sorted(plan.changes) == [
        ("r1", "technical", "releases"),
        ("r3", "technical", "bug-fixes"),
    ]
    assert plan.kept == 1
    assert plan.below_threshold == 1
    assert plan.no_embedding == 1
    assert plan.per_room == {"bug-fixes": 1, "general": 2, "releases": 2}
    assert col.updates == []  # planning writes nothing


def _rows_with_diary():
    diary = {"wing": "w", "room": "diary", "agent": "ada", "type": "diary_entry"}
    return _rows() + [
        {"id": "d1", "meta": dict(diary), "doc": "cut the release", "emb": [1.0, 0.0]},
        {"id": "d2", "meta": dict(diary), "doc": "fix the bug", "emb": [0.0, 1.0]},
        {
            # Filed by hand into a room of that name: no agent, so not in any diary.
            "id": "h1",
            "meta": {"wing": "w", "room": "diary"},
            "doc": "release checklist",
            "emb": [1.0, 0.0],
        },
    ]


def test_plan_rooms_over_every_room_leaves_agent_diary_entries():
    col = FakeCollection(_rows_with_diary())
    decider = EmbeddingRoomDecider(_room_set(), FakeEmbed())
    plan = plan_rooms(col, "w", decider, threshold=0.75, from_rooms=None)
    assert sorted(plan.changes) == [
        ("h1", "diary", "releases"),
        ("r1", "technical", "releases"),
        ("r3", "technical", "bug-fixes"),
    ]
    assert plan.per_room["diary"] == 2
    assert (plan.total, plan.kept) == (8, 3)
    assert (plan.diary_kept, plan.diary_moved) == (2, 0)


def test_plan_rooms_moves_agent_diary_entries_only_when_diary_is_named():
    col = FakeCollection(_rows_with_diary())
    decider = EmbeddingRoomDecider(_room_set(), FakeEmbed())
    plan = plan_rooms(col, "w", decider, threshold=0.75, from_rooms=frozenset({"diary"}))
    assert sorted(plan.changes) == [
        ("d1", "diary", "releases"),
        ("d2", "diary", "bug-fixes"),
        ("h1", "diary", "releases"),
    ]
    assert (plan.diary_kept, plan.diary_moved) == (0, 2)


def test_plan_examples_and_excerpts():
    col = FakeCollection(_rows())
    plan = plan_rooms(
        col, "w", EmbeddingRoomDecider(_room_set(), FakeEmbed()), threshold=0.75, from_rooms=None
    )
    assert set(plan.examples) == {"releases", "bug-fixes"}
    assert plan.examples["releases"][0][0] == "r1"
    excerpts = plan.example_excerpts(col, per_room=1)
    assert excerpts["releases"] == ["[1.00] cut the release"]
    assert excerpts["bug-fixes"] == ["[1.00] fix the bug"]


def test_apply_plan_updates_room_and_last_modified_only():
    col = FakeCollection(_rows())
    plan = plan_rooms(
        col, "w", EmbeddingRoomDecider(_room_set(), FakeEmbed()), threshold=0.75, from_rooms=None
    )
    assert apply_plan(col, plan) == 2
    assert col.rows["r1"]["meta"]["room"] == "releases"
    assert col.rows["r3"]["meta"]["room"] == "bug-fixes"
    assert col.rows["r1"]["doc"] == "cut the release"
    assert set(col.updates[0][1][0]) == {"room", "last_modified"}
    assert col.rows["r4"]["meta"]["room"] == "general"


def test_embedding_decider_uses_exemplar_centroids_when_collection_given():
    col = FakeCollection(_rows())
    rs = RoomSet(
        wing="w",
        rooms=[
            RoomSpec("releases", "unrelated words", exemplars=["r1", "r2"]),
            RoomSpec("bug-fixes", "bug reports"),  # no exemplars → description embedding
        ],
    )
    decider = EmbeddingRoomDecider(rs, FakeEmbed(), col=col)
    assert decider.prototype_source == {"releases": "centroid of 2", "bug-fixes": "description"}
    assert decider.prototypes[0] == pytest.approx([0.95, 0.05])
    assert decider.prototypes[1] == [0.0, 1.0]
    assert (
        decider.decide([{"id": "q", "metadata": {}, "embedding": [1.0, 0.0]}])[0][0] == "releases"
    )


def test_embedding_decider_prefers_embed_query():
    class QueryEmbed(FakeEmbed):
        def __init__(self):
            self.query_calls = 0

        def embed_query(self, texts):
            self.query_calls += 1
            return self(texts)

    embed = QueryEmbed()
    EmbeddingRoomDecider(_room_set(), embed)
    assert embed.query_calls == 1


# ── CLI ──


def test_cmd_rooms_apply_dry_run_then_yes(tmp_path, monkeypatch, capsys):
    import mempalace.cli as cli

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(cfg, _room_set())
    col = FakeCollection(_rows())
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    import contextlib

    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())

    cli.cmd_rooms(
        Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=False)
    )
    out = capsys.readouterr().out
    assert "2 would move" in out and "Dry run" in out
    assert col.updates == []

    cli.cmd_rooms(
        Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=True)
    )
    out = capsys.readouterr().out
    assert "Moved 2 drawers" in out
    assert col.rows["r1"]["meta"]["room"] == "releases"


@pytest.mark.parametrize("yes", [False, True])
@pytest.mark.parametrize(
    "scope, said, unsaid",
    [
        ("all", "Left 2 agent diary drawers in room 'diary'", "WARNING"),
        ("diary", "WARNING: 2 of the drawers to move are agent diary entries", "Left "),
        (None, "general", "agent diary"),
    ],
)
def test_cmd_rooms_apply_reports_the_diary(tmp_path, monkeypatch, capsys, scope, said, unsaid, yes):
    import contextlib

    import mempalace.cli as cli

    save_room_set(MempalaceConfig(palace_path=str(tmp_path)), _room_set())
    col = FakeCollection(_rows_with_diary())
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.palace.get_closets_collection", lambda *a, **k: None)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())
    cli.cmd_rooms(
        Namespace(
            rooms_action="apply",
            palace=str(tmp_path),
            wing="w",
            threshold=0.75,
            from_rooms=scope,
            yes=yes,
        )
    )
    out = capsys.readouterr().out
    assert said in out
    assert unsaid not in out


def test_cmd_rooms_apply_without_room_set_exits_1(tmp_path, capsys):
    import mempalace.cli as cli

    with pytest.raises(SystemExit) as exc:
        cli.cmd_rooms(
            Namespace(
                rooms_action="apply", palace=str(tmp_path), wing="w", threshold=None, yes=False
            )
        )
    assert exc.value.code == 1
    assert "rooms propose" in capsys.readouterr().out


def test_cmd_rooms_propose_saves_file(tmp_path, monkeypatch, capsys):
    import mempalace.cli as cli

    col = FakeCollection(_rows())
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    provider = FakeProvider('{"rooms": [{"name": "releases", "description": "d", "keywords": []}]}')
    seen = {}

    def fake_get_provider(**kw):
        seen.update(kw)
        return provider

    monkeypatch.setattr(cli, "get_provider", fake_get_provider)
    cli.cmd_rooms(
        Namespace(
            rooms_action="propose",
            palace=str(tmp_path),
            wing="w",
            sample=3,
            seed=0,
            max_rooms=8,
            llm_provider="ollama",
            llm_model="m",
            llm_endpoint=None,
            llm_api_key=None,
            accept_external_llm=False,
        )
    )
    out = capsys.readouterr().out
    assert "Proposed 1 rooms" in out
    data = json.loads((tmp_path / "rooms" / "w.json").read_text())
    assert data["rooms"][0]["name"] == "releases"
    assert data["sample_size"] == 3
    assert seen["timeout"] == 600  # Namespace omits llm_timeout → default


def test_cmd_rooms_propose_refuses_external_without_consent(tmp_path, monkeypatch, capsys):
    import mempalace.cli as cli

    class External(FakeProvider):
        endpoint = "https://api.example.com"

        @property
        def is_external_service(self):
            return True

    monkeypatch.setattr(cli, "get_provider", lambda **kw: External("{}"))
    with pytest.raises(SystemExit) as exc:
        cli.cmd_rooms(
            Namespace(
                rooms_action="propose",
                palace=str(tmp_path),
                wing="w",
                sample=3,
                seed=0,
                max_rooms=8,
                llm_provider="openai-compat",
                llm_model="m",
                llm_endpoint="https://api.example.com",
                llm_api_key="k",
                accept_external_llm=False,
            )
        )
    assert exc.value.code == 1
    assert "EXTERNAL" in capsys.readouterr().out


def test_cmd_rooms_consent_lets_the_availability_check_use_an_env_key(
    tmp_path, monkeypatch, capsys
):
    """--accept-external-llm covers a key from OPENAI_API_KEY: the requests
    after it send that key, so the availability check must be allowed to."""
    import mempalace.cli as cli

    seen = {}

    class External(FakeProvider):
        endpoint = "https://api.example.com"
        api_key_source = "env"

        @property
        def is_external_service(self):
            return True

        def check_available(self):
            seen["accepted"] = getattr(self, "external_use_accepted", False)
            return False, "stop here"

    monkeypatch.setattr(cli, "get_provider", lambda **kw: External("{}"))
    args = Namespace(
        rooms_action="propose",
        palace=str(tmp_path),
        wing="w",
        sample=3,
        seed=0,
        max_rooms=8,
        llm_provider="openai-compat",
        llm_model="m",
        llm_endpoint="https://api.example.com",
        llm_api_key=None,
        accept_external_llm=True,
    )
    with pytest.raises(SystemExit):
        cli.cmd_rooms(args)
    assert seen["accepted"] is True


def test_main_dispatches_rooms(monkeypatch):
    import mempalace.cli as cli

    seen = {}
    monkeypatch.setattr(cli, "cmd_rooms", lambda args: seen.update(vars(args)))
    monkeypatch.setattr(
        "sys.argv", ["mempalace", "rooms", "apply", "--wing", "w", "--threshold", "0.4", "--yes"]
    )
    cli.main()
    assert (
        seen["rooms_action"] == "apply"
        and seen["wing"] == "w"
        and seen["threshold"] == 0.4
        and seen["yes"]
    )


def _rekey_closets(closets, plan):
    """The closet phase `rooms apply` runs: plan the moves, then move by id."""
    from mempalace.rooms import closet_targets, plan_closet_moves, rekey_closets_by_ids

    targets, ambiguous = closet_targets(plan)
    moves = plan_closet_moves(closets, plan.wing, targets)
    return {"moved": rekey_closets_by_ids(closets, plan.wing, moves), "ambiguous": ambiguous}


def test_rekey_closets_follows_the_drawers_and_reports_splits():
    rows = [
        {
            "id": "a",
            "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
            "doc": "cut the release",
            "emb": [1.0, 0.0],
        },
        {
            "id": "b",
            "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
            "doc": "release notes",
            "emb": [1.0, 0.0],
        },
        {
            "id": "c",
            "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
            "doc": "fix the bug",
            "emb": [0.0, 1.0],
        },
        {
            "id": "d",
            "meta": {"wing": "w", "room": "technical", "source_file": "s2"},
            "doc": "fix the bug",
            "emb": [0.0, 1.0],
        },
    ]
    col = FakeCollection(rows)
    plan = plan_rooms(col, "w", EmbeddingRoomDecider(_room_set(), FakeEmbed()), threshold=0.75)
    apply_plan(col, plan)

    closets = FakeCollection(
        [
            {"id": "k1", "meta": {"wing": "w", "room": "technical", "source_file": "s1"}},
            {"id": "k2", "meta": {"wing": "w", "room": "technical", "source_file": "s2"}},
            {"id": "k3", "meta": {"wing": "w", "room": "decisions", "source_file": "s1"}},
            {"id": "k4", "meta": {"wing": "other", "room": "technical", "source_file": "s1"}},
        ]
    )
    report = _rekey_closets(closets, plan)
    # s1 split across two rooms, so its closet cannot represent both and stays
    # put; s2 moved wholly, so its closet follows.
    assert closets.rows["k1"]["meta"]["room"] == "technical"
    assert closets.rows["k2"]["meta"]["room"] == "bug-fixes"
    assert closets.rows["k3"]["meta"]["room"] == "decisions"  # other room: untouched
    assert closets.rows["k4"]["meta"]["room"] == "technical"  # other wing: untouched
    assert report == {"moved": 1, "ambiguous": 3}


def test_rekey_closets_leaves_a_source_whose_drawers_only_partly_moved():
    """A closet indexes the whole source: moving it would strand the stayers."""
    rows = [
        {
            "id": "a",
            "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
            "doc": "cut the release",
            "emb": [1.0, 0.0],
        },
        # Below the threshold, so it stays in technical.
        {
            "id": "b",
            "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
            "doc": "unrelated",
            "emb": [0.71, 0.71],
        },
    ]
    col = FakeCollection(rows)
    plan = plan_rooms(col, "w", EmbeddingRoomDecider(_room_set(), FakeEmbed()), threshold=0.9)
    apply_plan(col, plan)
    closets = FakeCollection(
        [{"id": "k", "meta": {"wing": "w", "room": "technical", "source_file": "s1"}}]
    )
    assert _rekey_closets(closets, plan) == {"moved": 0, "ambiguous": 1}
    assert closets.rows["k"]["meta"]["room"] == "technical"


@pytest.mark.parametrize("wing", ["w", "-Users-fixture-Documents-project"])
def test_cmd_rooms_apply_retry_finishes_closets_after_drawers_completed(
    tmp_path, monkeypatch, capsys, wing
):
    """Killed after the drawer phase: the retry has no drawer to move but must
    still move the closets, from the decisions the first run recorded."""
    import contextlib

    import mempalace.cli as cli
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    approved = _room_set()
    approved.wing = wing
    room_path = save_room_set(cfg, approved)
    rows = [
        {
            "id": "a",
            "meta": {"wing": wing, "room": "technical", "source_file": "s1"},
            "doc": "cut the release",
            "emb": [1.0, 0.0],
        },
        {
            "id": "b",
            "meta": {"wing": wing, "room": "technical", "source_file": "s2"},
            "doc": "fix the bug",
            "emb": [0.0, 1.0],
        },
    ]
    col = FakeCollection(rows)
    closets = FakeCollection(
        [
            {"id": "k1", "meta": {"wing": wing, "room": "technical", "source_file": "s1"}},
            {"id": "k2", "meta": {"wing": wing, "room": "technical", "source_file": "s2"}},
        ]
    )
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.palace.get_closets_collection", lambda *a, **k: closets)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())

    real_update = closets.update

    def dies(**kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(closets, "update", dies)
    ns = Namespace(rooms_action="apply", palace=str(tmp_path), wing=wing, threshold=0.75, yes=True)
    with pytest.raises(KeyboardInterrupt):
        cli.cmd_rooms(ns)
    assert col.rows["a"]["meta"]["room"] == "releases"  # drawer phase finished
    assert closets.rows["k1"]["meta"]["room"] == "technical"  # closet phase did not
    marker = pending_apply_path(cfg, wing)
    assert os.path.isfile(marker)
    if wing.startswith("-"):
        os.rename(room_path, tmp_path / "rooms" / f"{wing}.json")
        os.rename(marker, tmp_path / "rooms" / f"{wing}.apply-pending.json")

    monkeypatch.setattr(closets, "update", real_update)
    capsys.readouterr()
    cli.cmd_rooms(ns)
    out = capsys.readouterr().out
    assert "Resuming an interrupted apply" in out and "2 closets followed" in out
    assert closets.rows["k1"]["meta"]["room"] == "releases"
    assert closets.rows["k2"]["meta"]["room"] == "bug-fixes"
    assert not os.path.exists(pending_apply_path(cfg, wing))
    assert all(row["meta"]["wing"] == wing for row in col.rows.values())

    # A completed apply re-run is a no-op.
    cli.cmd_rooms(ns)
    assert "Nothing to change" in capsys.readouterr().out


def test_cmd_rooms_apply_refuses_to_resume_with_different_options(tmp_path, monkeypatch, capsys):
    """The pending closet targets come from the first run's plan. A retry that
    would plan differently must not finish that closet phase against other
    drawer moves; it stops and names the options that finish the first run."""
    import contextlib

    import mempalace.cli as cli
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(cfg, _room_set())
    col = FakeCollection(
        [
            {
                "id": "a",
                "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
                "doc": "cut the release",
                "emb": [1.0, 0.0],
            }
        ]
    )
    closets = FakeCollection(
        [{"id": "k1", "meta": {"wing": "w", "room": "technical", "source_file": "s1"}}]
    )
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.palace.get_closets_collection", lambda *a, **k: closets)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())

    real_update = closets.update

    def dies(**kw):
        raise KeyboardInterrupt

    monkeypatch.setattr(closets, "update", dies)
    first = Namespace(
        rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=True
    )
    with pytest.raises(KeyboardInterrupt):
        cli.cmd_rooms(first)
    monkeypatch.setattr(closets, "update", real_update)
    capsys.readouterr()

    other = Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.9, yes=True)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_rooms(other)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "--threshold 0.75" in out
    assert closets.rows["k1"]["meta"]["room"] == "technical"
    assert os.path.isfile(pending_apply_path(cfg, "w"))

    # An edited room set is refused too, without offering flags that cannot help.
    room_set_file = tmp_path / "rooms" / "w.json"
    room_set_file.write_text(room_set_file.read_text().replace("releases", "shipping"))
    with pytest.raises(SystemExit):
        cli.cmd_rooms(first)
    assert "room set has changed" in capsys.readouterr().out


def test_cmd_rooms_apply_resumes_a_marker_written_before_inputs_were_recorded(
    tmp_path, monkeypatch, capsys
):
    import contextlib

    import mempalace.cli as cli
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(cfg, _room_set())
    col = FakeCollection([])
    closets = FakeCollection(
        [{"id": "k1", "meta": {"wing": "w", "room": "technical", "source_file": "s1"}}]
    )
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.palace.get_closets_collection", lambda *a, **k: closets)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())
    marker = pending_apply_path(cfg, "w")
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    with open(marker, "w", encoding="utf-8") as f:
        json.dump({"wing": "w", "ambiguous": 0, "closets": [["s1", "technical", "releases"]]}, f)

    cli.cmd_rooms(
        Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.9, yes=True)
    )
    assert "Resuming an interrupted apply" in capsys.readouterr().out
    assert closets.rows["k1"]["meta"]["room"] == "releases"
    assert not os.path.exists(marker)


def test_cmd_rooms_apply_keeps_the_marker_when_closets_fail_to_open(tmp_path, monkeypatch, capsys):
    """A failure after the drawer phase must retain the valid closet snapshot."""
    import contextlib

    import mempalace.cli as cli
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(cfg, _room_set())
    col = FakeCollection(
        [
            {
                "id": "a",
                "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
                "doc": "cut the release",
                "emb": [1.0, 0.0],
            }
        ]
    )
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())
    ns = Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=True)
    closets = FakeCollection(
        [{"id": "k1", "meta": {"wing": "w", "room": "technical", "source_file": "s1"}}]
    )
    opens = 0

    def broken(*a, **k):
        nonlocal opens
        opens += 1
        if opens == 1:
            return closets
        raise OSError("disk I/O error")

    monkeypatch.setattr("mempalace.palace.get_closets_collection", broken)
    with pytest.raises(OSError):
        cli.cmd_rooms(ns)
    assert os.path.isfile(pending_apply_path(cfg, "w"))  # recovery still pending
    assert col.rows["a"]["meta"]["room"] == "releases"
    assert closets.rows["k1"]["meta"]["room"] == "technical"

    monkeypatch.setattr("mempalace.palace.get_closets_collection", lambda *a, **k: closets)
    cli.cmd_rooms(ns)
    assert closets.rows["k1"]["meta"]["room"] == "releases"
    assert not os.path.exists(pending_apply_path(cfg, "w"))


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("failure_stage", ["open", "read"])
def test_cmd_rooms_apply_snapshot_failure_does_not_write(
    tmp_path, monkeypatch, capsys, pending, failure_stage
):
    """An unreadable snapshot is never a successful empty snapshot, even on retry."""
    import contextlib
    from pathlib import Path

    import mempalace.cli as cli
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(cfg, _room_set())
    col = FakeCollection(
        [
            {
                "id": "a",
                "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
                "doc": "cut the release",
                "emb": [1.0, 0.0],
            }
        ]
    )
    closets = FakeCollection(
        [{"id": "k1", "meta": {"wing": "w", "room": "technical", "source_file": "s1"}}]
    )
    marker = Path(pending_apply_path(cfg, "w"))
    if pending:
        # A safe legacy marker still needs its identities resolved before writing.
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps({"wing": "w", "closets": [["s1", "technical", "releases"]]}),
            encoding="utf-8",
        )
    before = marker.read_bytes() if pending else None
    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())
    real_get = closets.get
    failed = False

    def fail_once():
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("transient closet snapshot failure")

    def open_closets(*a, **k):
        if failure_stage == "open":
            fail_once()
        return closets

    def read_closets(**kwargs):
        if failure_stage == "read":
            fail_once()
        return real_get(**kwargs)

    monkeypatch.setattr("mempalace.palace.get_closets_collection", open_closets)
    monkeypatch.setattr(closets, "get", read_closets)
    ns = Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=True)
    with pytest.raises(OSError, match="transient closet snapshot failure"):
        cli.cmd_rooms(ns)
    assert not col.updates and not closets.updates
    assert col.rows["a"]["meta"]["room"] == "technical"
    assert closets.rows["k1"]["meta"]["room"] == "technical"
    assert "Moved" not in capsys.readouterr().out
    if pending:
        assert marker.read_bytes() == before
    else:
        assert not marker.exists()

    cli.cmd_rooms(ns)
    assert col.rows["a"]["meta"]["room"] == "releases"
    assert closets.rows["k1"]["meta"]["room"] == "releases"
    assert col.rows["a"]["doc"] == "cut the release"
    assert "1 closets followed" in capsys.readouterr().out
    assert not marker.exists()


def test_cmd_rooms_apply_without_a_closet_collection(tmp_path, monkeypatch, capsys):
    """A collection that was never initialized still permits a drawer-only apply."""
    import contextlib

    import mempalace.cli as cli
    from mempalace.backends import CollectionNotInitializedError
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(cfg, _room_set())
    col = FakeCollection(
        [
            {
                "id": "a",
                "meta": {"wing": "w", "room": "technical", "source_file": "s1"},
                "doc": "cut the release",
                "emb": [1.0, 0.0],
            }
        ]
    )

    def absent(*a, **k):
        raise CollectionNotInitializedError("mempalace_closets")

    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.palace.get_closets_collection", absent)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())
    cli.cmd_rooms(
        Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=True)
    )
    assert col.rows["a"]["meta"]["room"] == "releases"
    assert "Moved 1 drawers. 0 closets followed." in capsys.readouterr().out
    assert not os.path.exists(pending_apply_path(cfg, "w"))


def test_rekey_closets_retry_does_not_follow_intermediate_room():
    """Chained plan general→technical and technical→releases: a closet already
    moved to technical must not be fed into the second mapping on retry.

    Regression for the review finding on PR #2654 (F3).
    """
    from mempalace.rooms import (
        plan_closet_moves,
        rekey_closets_by_ids,
    )

    targets = {
        ("session.jsonl", "general"): "technical",
        ("session.jsonl", "technical"): "releases",
    }
    # First pass against the original rooms (batch of two closets).
    closets = FakeCollection(
        [
            {
                "id": "a-first",
                "meta": {"wing": "w", "room": "general", "source_file": "session.jsonl"},
            },
            {
                "id": "b-second",
                "meta": {"wing": "w", "room": "technical", "source_file": "session.jsonl"},
            },
        ]
    )
    moves = plan_closet_moves(closets, "w", targets)
    assert moves == {
        "a-first": ["session.jsonl", "general", "technical"],
        "b-second": ["session.jsonl", "technical", "releases"],
    }

    calls = {"n": 0}
    real_update = closets.update

    def interrupt(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # Simulate first batch succeeding then interruption before more work.
            # With two ids in one batch, interrupt after applying by raising on a
            # second call; apply the first batch manually then raise.
            real_update(**kwargs)
            raise RuntimeError("simulated interruption before second closet batch")
        return real_update(**kwargs)

    closets.update = interrupt
    try:
        rekey_closets_by_ids(closets, "w", moves)
    except RuntimeError:
        pass
    # After interrupt, a-first is technical; b-second may be releases if same batch.
    # Force the reviewed mid-state: a-first in technical, b-second in releases.
    closets.rows["a-first"]["meta"]["room"] = "technical"
    closets.rows["b-second"]["meta"]["room"] = "releases"

    # Retry with the SAME moves snapshot (as a pending marker would).
    closets.update = real_update
    moved = rekey_closets_by_ids(closets, "w", moves)
    assert closets.rows["a-first"]["meta"]["room"] == "technical"
    assert closets.rows["b-second"]["meta"]["room"] == "releases"
    assert moved == 0  # both already at recorded destinations

    # The old (source, current_room) lookup double-moves a-first.
    legacy = FakeCollection(
        [
            {
                "id": "a-first",
                "meta": {"wing": "w", "room": "technical", "source_file": "session.jsonl"},
            },
            {
                "id": "b-second",
                "meta": {"wing": "w", "room": "releases", "source_file": "session.jsonl"},
            },
        ]
    )
    # Demonstrate the defect class: matching current room against the plan map.
    legacy_moved_ids = []
    for row in legacy.rows.values():
        key = (row["meta"]["source_file"], row["meta"]["room"])
        if key in targets and targets[key] != row["meta"]["room"]:
            legacy_moved_ids.append(row["id"])
    assert "a-first" in legacy_moved_ids


def test_cmd_rooms_apply_resume_keeps_drawer_and_closet_aligned(tmp_path, monkeypatch, capsys):
    """Interrupt mid-closet-phase with a chained room plan; retry must not
    move an already-completed closet into the next mapping."""
    import contextlib

    import mempalace.cli as cli
    from mempalace.rooms import pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_room_set(
        cfg,
        RoomSet(
            "w",
            [
                RoomSpec("technical", "technical", exemplars=["a-first"]),
                RoomSpec("releases", "release", exemplars=["b-second"]),
            ],
        ),
    )
    # Drawers already in their destinations (drawer phase finished).
    col = FakeCollection(
        [
            {
                "id": "a-first",
                "meta": {"wing": "w", "room": "technical", "source_file": "session.jsonl"},
                "doc": "technical work",
                "emb": [1.0, 0.0],
            },
            {
                "id": "b-second",
                "meta": {"wing": "w", "room": "releases", "source_file": "session.jsonl"},
                "doc": "cut the release",
                "emb": [0.0, 1.0],
            },
        ]
    )
    # Closet a-first already followed to technical; b-second still needs releases.
    # Pending marker records the original id destinations from the first plan.
    closets = FakeCollection(
        [
            {
                "id": "a-first",
                "meta": {"wing": "w", "room": "technical", "source_file": "session.jsonl"},
            },
            {
                "id": "b-second",
                "meta": {"wing": "w", "room": "technical", "source_file": "session.jsonl"},
            },
        ]
    )
    from mempalace.rooms import GENERIC_ROOMS, apply_inputs, save_pending_apply

    marker = pending_apply_path(cfg, "w")
    save_pending_apply(
        cfg,
        "w",
        {
            ("session.jsonl", "general"): "technical",
            ("session.jsonl", "technical"): "releases",
        },
        0,
        apply_inputs(cfg, "w", 0.75, GENERIC_ROOMS),
        moves={
            "a-first": ["session.jsonl", "general", "technical"],
            "b-second": ["session.jsonl", "technical", "releases"],
        },
    )
    assert os.path.isfile(marker)

    monkeypatch.setattr("mempalace.palace.get_collection", lambda *a, **k: col)
    monkeypatch.setattr("mempalace.palace.get_closets_collection", lambda *a, **k: closets)
    monkeypatch.setattr("mempalace.embedding.get_embedding_function", lambda: FakeEmbed())
    monkeypatch.setattr("mempalace.palace.mine_palace_lock", lambda p: contextlib.nullcontext())

    cli.cmd_rooms(
        Namespace(rooms_action="apply", palace=str(tmp_path), wing="w", threshold=0.75, yes=True)
    )
    out = capsys.readouterr().out
    assert "Resuming an interrupted apply" in out
    assert closets.rows["a-first"]["meta"]["room"] == "technical"
    assert closets.rows["b-second"]["meta"]["room"] == "releases"
    assert col.rows["a-first"]["meta"]["room"] == closets.rows["a-first"]["meta"]["room"]
    assert not os.path.exists(marker)


def test_load_pending_apply_refuses_overlapping_legacy_marker(tmp_path):
    """Legacy markers with chained targets cannot safely resume; refuse them."""
    from mempalace.rooms import load_pending_apply, pending_apply_path

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    marker = pending_apply_path(cfg, "w")
    os.makedirs(os.path.dirname(marker), exist_ok=True)
    with open(marker, "w", encoding="utf-8") as f:
        json.dump(
            {
                "wing": "w",
                "ambiguous": 0,
                "closets": [
                    ["session.jsonl", "general", "technical"],
                    ["session.jsonl", "technical", "releases"],
                ],
            },
            f,
        )
    with pytest.raises(ValueError, match="overlapping closet targets"):
        load_pending_apply(cfg, "w")
