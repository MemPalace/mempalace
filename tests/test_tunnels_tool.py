"""Tests for mempalace.tunnels_tool — reviewable tunnel proposals and artifact pruning."""

import json
from argparse import Namespace
from itertools import permutations

import pytest

from mempalace.config import MempalaceConfig
from mempalace.tunnels_tool import (
    ambiguous_entity_spellings,
    apply_proposal,
    load_proposal,
    propose_tunnels,
    prune_tunnels,
    save_proposal,
)

HALLWAYS = [
    {
        "wing": "acme_app",
        "entity_a": "ChatStore",
        "entity_b": "RootView",
        "co_occurrence_count": 240,
    },
    {
        "wing": "mempalace-ts",
        "entity_a": "ChatStore.swift",
        "entity_b": "Bridge",
        "co_occurrence_count": 12,
    },
    {
        "wing": "meshkit",
        "entity_a": "swim.zig",
        "entity_b": "codec.zig",
        "co_occurrence_count": 195,
    },
    {"wing": "ringdb", "entity_a": "swim.zig", "entity_b": "MeshKit", "co_occurrence_count": 40},
    {
        "wing": "acme_app",
        "entity_a": "content",
        "entity_b": "RootView",
        "co_occurrence_count": 90,
    },
    {"wing": "ringdb", "entity_a": "content", "entity_b": "MeshKit", "co_occurrence_count": 80},
    {"wing": "gone", "entity_a": "swim.zig", "entity_b": "X", "co_occurrence_count": 999},
]
WINGS = {"acme_app", "mempalace-ts", "meshkit", "ringdb"}


def test_propose_ranks_by_weaker_side_and_drops_generic_and_missing_wings():
    plan = propose_tunnels(HALLWAYS, WINGS)
    rows = [(r["entity"], r["wing_a"], r["wing_b"], r["strength"]) for r in plan["tunnels"]]
    assert rows == [
        ("swim.zig", "meshkit", "ringdb", 40),
        ("ChatStore", "acme_app", "mempalace-ts", 12),
    ]
    assert plan["candidates"] == 2
    assert propose_tunnels(HALLWAYS, WINGS, max_tunnels=1)["tunnels"][0]["entity"] == "swim.zig"


def test_proposal_round_trip_apply_and_validation(tmp_path, monkeypatch):
    import mempalace.palace_graph as pg

    tunnel_file = tmp_path / "tunnels.json"
    monkeypatch.setattr(pg, "_get_tunnel_file", lambda *a, **k: str(tunnel_file))
    monkeypatch.setattr(pg, "_legacy_tunnel_file", lambda: str(tmp_path / "legacy.json"))
    cfg = MempalaceConfig(palace_path=str(tmp_path))
    plan = propose_tunnels(HALLWAYS, WINGS)
    save_proposal(cfg, plan)
    loaded = load_proposal(cfg)
    assert apply_proposal(loaded) == 2
    stored = pg.list_tunnels()
    assert {(t["source"]["room"], t["kind"]) for t in stored} == {
        ("entity:swim.zig", "entity"),
        ("entity:ChatStore", "entity"),
    }
    assert apply_proposal(loaded) == 0 and len(pg.list_tunnels()) == 2  # idempotent
    path = tmp_path / "tunnels" / "proposal.json"
    path.write_text(json.dumps({"tunnels": [{"entity": "", "wing_a": "a", "wing_b": "b"}]}))
    with pytest.raises(ValueError):
        load_proposal(cfg)


def test_prune_removes_generic_dangling_and_duplicate_spellings():
    tunnels = [
        {
            "access_count": 3,
            "source": {"wing": "acme_app", "room": "entity:ChatStore"},
            "target": {"wing": "mempalace-ts", "room": "entity:ChatStore"},
        },
        {
            "access_count": 0,
            "source": {"wing": "mempalace-ts", "room": "entity:ChatStore.swift"},
            "target": {"wing": "acme_app", "room": "entity:ChatStore.swift"},
        },
        {
            "access_count": 0,
            "source": {"wing": "acme_app", "room": "entity:content"},
            "target": {"wing": "ringdb", "room": "entity:content"},
        },
        {
            "access_count": 0,
            "source": {"wing": "meshkit", "room": "entity:swim.zig"},
            "target": {"wing": "gone", "room": "entity:swim.zig"},
        },
        {
            "access_count": 0,
            "source": {"wing": "meshkit", "room": "decisions"},
            "target": {"wing": "ringdb", "room": "decisions"},
        },
    ]
    kept, report = prune_tunnels(tunnels, WINGS)
    assert report == {
        "total": 5,
        "generic": 1,
        "dangling": 1,
        "duplicates": 1,
        "removed": 3,
        "kept_shared": [],
    }
    assert [t["source"]["room"] for t in kept] == ["entity:ChatStore", "decisions"]


def _tunnel(wing_a, wing_b, room="decisions"):
    return {
        "id": f"{wing_a}/{wing_b}/{room}",
        "source": {"wing": wing_a, "room": room},
        "target": {"wing": wing_b, "room": room},
    }


def test_prune_keeps_and_reports_what_another_palace_may_own():
    theirs = _tunnel("b-api", "b_db")
    half_theirs = _tunnel("b_api", "gone")
    their_generic = _tunnel("b_api", "b_db", "entity:content")
    ours = _tunnel("meshkit", "ringdb")
    orphans = [_tunnel("meshkit", "gone"), _tunnel("gone", "gone_too")]
    tunnels = [theirs, half_theirs, their_generic, ours, *orphans]

    kept, report = prune_tunnels(tunnels, WINGS, {"beta": {"b_api", "b-db"}})
    assert kept == [theirs, half_theirs, their_generic, ours]
    assert (report["dangling"], report["generic"], report["removed"]) == (2, 0, 2)
    assert [t for t, _ in report["kept_shared"]] == [theirs, half_theirs, their_generic]
    assert all("beta" in reason for _, reason in report["kept_shared"])

    # A palace whose wings cannot be listed may own any tunnel that is
    # dangling here, but not a generic one between two wings of this palace.
    generic = _tunnel("meshkit", "ringdb", "entity:content")
    kept, report = prune_tunnels([*tunnels, generic], WINGS, {"beta": None})
    assert kept == tunnels
    assert report["generic"] == report["removed"] == 1
    assert len(report["kept_shared"]) == 5


def _palace(path, wings):
    from mempalace.palace import get_collection

    get_collection(str(path), create=True, backend="sqlite_exact").upsert(
        ids=[f"drawer_{w}" for w in wings],
        documents=[f"notes of {w}" for w in wings],
        metadatas=[{"wing": w, "room": "decisions"} for w in wings],
        embeddings=[[1.0, 0.0] for _ in wings],
    )
    return str(path)


def test_cmd_prune_keeps_tunnels_of_a_sibling_palace(tmp_path, capsys):
    import mempalace.cli as cli

    alpha = _palace(tmp_path / "alpha", ["a_api", "a_db"])
    _palace(tmp_path / "beta", ["b_api", "b_db"])
    # A backup of alpha still lists the wing alpha has since dropped, and a
    # plain folder is not a palace: neither may keep alpha's orphan alive.
    _palace(tmp_path / "alpha.pre-migrate.20260101_000000", ["a_api", "a_gone"])
    (tmp_path / "notes").mkdir()
    theirs, ours = _tunnel("b_api", "b_db"), _tunnel("a_api", "a_db")
    tunnel_file = tmp_path / "tunnels.json"
    tunnel_file.write_text(json.dumps([theirs, ours, _tunnel("a_api", "a_gone")]))
    before = tunnel_file.read_bytes()

    args = Namespace(tunnels_action="prune", yes=False, palace=alpha)
    cli.cmd_tunnels(args)
    out = capsys.readouterr().out
    assert "1 of 3 tunnels are artifacts" in out
    assert "Keeping 1 tunnel(s)" in out
    assert "b_api/decisions <-> b_db/decisions" in out and "palace 'beta'" in out
    assert "a_gone" not in out
    assert tunnel_file.read_bytes() == before

    args.yes = True
    cli.cmd_tunnels(args)
    assert "Removed 1." in capsys.readouterr().out
    assert json.loads(tunnel_file.read_text()) == [theirs, ours]

    # The owning palace can still prune its own orphans.
    tunnel_file.write_text(json.dumps([theirs, ours, _tunnel("b_api", "b_gone")]))
    cli.cmd_tunnels(Namespace(tunnels_action="prune", yes=True, palace=str(tmp_path / "beta")))
    assert json.loads(tunnel_file.read_text()) == [theirs, ours]


def test_cmd_prune_keeps_dangling_tunnels_when_a_sibling_cannot_be_read(tmp_path, capsys):
    import mempalace.cli as cli

    alpha = _palace(tmp_path / "alpha", ["a_api", "a_db"])
    (tmp_path / "remote").mkdir()
    (tmp_path / "remote" / "qdrant_backend.json").write_text("{}")
    tunnel_file = tmp_path / "tunnels.json"
    tunnel_file.write_text(json.dumps([_tunnel("x_api", "x_db")]))
    before = tunnel_file.read_bytes()

    cli.cmd_tunnels(Namespace(tunnels_action="prune", yes=True, palace=alpha))
    out = capsys.readouterr().out
    assert "0 of 1 tunnels are artifacts" in out
    assert "x_api/decisions <-> x_db/decisions" in out and "palace 'remote'" in out
    assert tunnel_file.read_bytes() == before


@pytest.mark.parametrize("content", [bytes(8192), b""], ids=["damaged-header", "truncated"])
@pytest.mark.parametrize("db_name", ["chroma.sqlite3", "sqlite_exact.sqlite3"])
def test_cmd_prune_keeps_tunnels_of_a_sibling_with_a_damaged_database(
    tmp_path, capsys, db_name, content
):
    import mempalace.cli as cli

    alpha = _palace(tmp_path / "alpha", ["a_api", "a_db"])
    # Backend detection needs a readable SQLite header, so it does not see
    # this palace. It may still be repaired and must not lose its tunnels.
    (tmp_path / "beta").mkdir()
    (tmp_path / "beta" / db_name).write_bytes(content)
    tunnel_file = tmp_path / "tunnels.json"
    tunnel_file.write_text(json.dumps([_tunnel("b_api", "b_db"), _tunnel("a_api", "a_db")]))
    before = tunnel_file.read_bytes()

    cli.cmd_tunnels(Namespace(tunnels_action="prune", yes=True, palace=alpha))
    out = capsys.readouterr().out
    assert "0 of 2 tunnels are artifacts" in out
    assert "b_api/decisions <-> b_db/decisions" in out and "palace 'beta'" in out
    assert tunnel_file.read_bytes() == before


@pytest.mark.parametrize(
    "name, is_backup",
    [
        ("alpha.backup", True),
        ("alpha.old.20260101_000000.4242", True),
        ("alpha.pre-migrate.20260101_000000", True),
        ("alpha.pre-rebuild-20260101-000000", True),
        ("alpha.backup-server", False),
        ("alpha.old.project", False),
        ("alpha.pre-migrate.notes", False),
        ("alpha.pre-rebuild-notes", False),
    ],
)
def test_cmd_prune_skips_only_backups_of_this_palace(tmp_path, name, is_backup):
    import mempalace.cli as cli

    alpha = _palace(tmp_path / "alpha", ["a_api"])
    _palace(tmp_path / name, ["b_api", "b_db"])
    tunnel_file = tmp_path / "tunnels.json"
    tunnel_file.write_text(json.dumps([_tunnel("b_api", "b_db")]))

    cli.cmd_tunnels(Namespace(tunnels_action="prune", yes=True, palace=alpha))
    assert len(json.loads(tunnel_file.read_text())) == (0 if is_backup else 1)


def test_cmd_tunnels_propose_prune_and_dispatch(tmp_path, monkeypatch, capsys):
    import mempalace.cli as cli
    import mempalace.palace_graph as pg

    tunnel_file = tmp_path / "tunnels.json"
    monkeypatch.setattr(pg, "_get_tunnel_file", lambda *a, **k: str(tunnel_file))
    monkeypatch.setattr(pg, "_legacy_tunnel_file", lambda: str(tmp_path / "legacy.json"))
    monkeypatch.setattr(
        "mempalace.hallways.list_hallways", lambda wing=None, config=None: list(HALLWAYS)
    )
    monkeypatch.setattr(
        "mempalace.palace_graph.sqlite_grouped_counts_reader",
        lambda config: lambda path, name: [("r", w, "", 1) for w in WINGS],
    )
    ns = dict(palace=str(tmp_path))
    cli.cmd_tunnels(Namespace(tunnels_action="propose", yes=False, max=60, **ns))
    out = capsys.readouterr().out
    assert "proposing the strongest 2" in out and "Plan saved" in out
    cli.cmd_tunnels(Namespace(tunnels_action="propose", yes=True, max=60, **ns))
    assert "Created 2 tunnels" in capsys.readouterr().out
    pg.create_tunnel("acme_app", "entity:content", "ringdb", "entity:content", kind="entity")
    cli.cmd_tunnels(Namespace(tunnels_action="prune", yes=False, **ns))
    assert "1 of 3 tunnels are artifacts" in capsys.readouterr().out
    cli.cmd_tunnels(Namespace(tunnels_action="prune", yes=True, **ns))
    assert "Removed 1." in capsys.readouterr().out
    assert len(pg.list_tunnels()) == 2

    seen = {}
    monkeypatch.setattr(cli, "cmd_tunnels", lambda args: seen.update(vars(args)))
    monkeypatch.setattr("sys.argv", ["mempalace", "tunnels", "prune", "--yes"])
    cli.main()
    assert seen["tunnels_action"] == "prune" and seen["yes"]


def test_propose_skips_existing_links_and_covers_unlinked_wings_first():
    existing = [
        {
            "source": {"wing": "meshkit", "room": "entity:swim.zig"},
            "target": {"wing": "ringdb", "room": "entity:swim.zig"},
        }
    ]
    plan = propose_tunnels(HALLWAYS, WINGS, existing_tunnels=existing)
    rows = [(r["entity"], r["wing_a"], r["wing_b"]) for r in plan["tunnels"]]
    assert rows == [("ChatStore", "acme_app", "mempalace-ts")]
    assert plan["candidates"] == 1

    # Coverage first: with one slot, a wing pair nobody reaches beats a
    # stronger link between wings that already have a tunnel.
    hallways = HALLWAYS + [
        {"wing": "meshkit", "entity_a": "Rope", "entity_b": "Q", "co_occurrence_count": 500},
        {"wing": "ringdb", "entity_a": "Rope", "entity_b": "Q", "co_occurrence_count": 500},
    ]
    plan = propose_tunnels(hallways, WINGS, max_tunnels=1, existing_tunnels=existing)
    assert [(r["entity"], r["strength"]) for r in plan["tunnels"]] == [("ChatStore", 12)]
    plan = propose_tunnels(hallways, WINGS, max_tunnels=2, existing_tunnels=existing)
    assert [r["entity"] for r in plan["tunnels"]] == ["Q", "ChatStore"]


def test_prune_keeps_two_links_that_swap_rooms_between_the_same_wings():
    tunnels = [
        {"source": {"wing": "a", "room": "x"}, "target": {"wing": "b", "room": "y"}},
        {"source": {"wing": "a", "room": "y"}, "target": {"wing": "b", "room": "x"}},
        {"source": {"wing": "b", "room": "y"}, "target": {"wing": "a", "room": "x"}},  # dup of 1st
    ]
    kept, report = prune_tunnels(tunnels, {"a", "b"})
    assert report["duplicates"] == 1 and len(kept) == 2


def test_prune_and_propose_normalize_wing_spellings():
    tunnels = [
        {
            "source": {"wing": "acme-app", "room": "entity:X"},
            "target": {"wing": "b", "room": "entity:X"},
        }
    ]
    kept, report = prune_tunnels(tunnels, {"acme_app", "b"})
    assert report["dangling"] == 0 and len(kept) == 1
    hallways = [
        {"wing": "acme-app", "entity_a": "Rope", "entity_b": "Q", "co_occurrence_count": 9},
        {"wing": "b", "entity_a": "Rope", "entity_b": "Q", "co_occurrence_count": 9},
    ]
    plan = propose_tunnels(hallways, {"acme_app", "b"})
    assert sorted(r["entity"] for r in plan["tunnels"]) == ["Q", "Rope"]


def test_load_proposal_rejects_non_object_rows(tmp_path):
    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_proposal(cfg, {"tunnels": ["not a row"]})
    with pytest.raises(ValueError, match="not an object"):
        load_proposal(cfg)


def test_cmd_tunnels_apply_skips_rows_naming_a_wing_that_is_gone(tmp_path, monkeypatch, capsys):
    """A plan sits under review; a wing may be split or renamed meanwhile."""
    import mempalace.cli as cli

    cfg = MempalaceConfig(palace_path=str(tmp_path))
    save_proposal(
        cfg,
        {
            "tunnels": [
                {"entity": "X", "wing_a": "a", "wing_b": "gone", "strength": 9},
                {"entity": "Y", "wing_a": "a", "wing_b": "b", "strength": 8},
            ]
        },
    )
    monkeypatch.setattr(
        "mempalace.palace_graph.sqlite_grouped_counts_reader",
        lambda config: lambda path, name: [("r", w, "", 1) for w in ("a", "b")],
    )
    created = []
    monkeypatch.setattr(
        "mempalace.palace_graph.create_tunnel", lambda **kw: created.append(kw["label"])
    )
    cli.cmd_tunnels(Namespace(tunnels_action="propose", palace=str(tmp_path), yes=True, max=60))
    out = capsys.readouterr().out
    assert created == ["shared entity: Y"]
    assert "Skipped 1 row" in out


def test_prune_keeps_two_files_that_only_share_a_basename():
    tunnels = [
        {
            "access_count": 1,
            "source": {"wing": "a", "room": "entity:src/models/user.py"},
            "target": {"wing": "b", "room": "entity:src/models/user.py"},
        },
        {
            "access_count": 0,
            "source": {"wing": "a", "room": "entity:tests/fixtures/user.py"},
            "target": {"wing": "b", "room": "entity:tests/fixtures/user.py"},
        },
        # A second spelling of the first file: a real duplicate.
        {
            "access_count": 0,
            "source": {"wing": "b", "room": "entity:models/user.py"},
            "target": {"wing": "a", "room": "entity:models/user.py"},
        },
    ]
    kept, report = prune_tunnels(tunnels, {"a", "b"})
    assert report["duplicates"] == 1
    assert [t["source"]["room"] for t in kept] == [
        "entity:src/models/user.py",
        "entity:tests/fixtures/user.py",
    ]


def test_propose_skips_an_existing_link_under_another_spelling_only():
    existing = [
        {
            "source": {"wing": "meshkit", "room": "entity:src/swim.zig"},
            "target": {"wing": "ringdb", "room": "entity:src/swim.zig"},
        }
    ]
    # swim.zig is the same file as src/swim.zig: already linked, not proposed.
    plan = propose_tunnels(HALLWAYS, WINGS, existing_tunnels=existing)
    assert "swim.zig" not in {r["entity"] for r in plan["tunnels"]}


def test_apply_proposal_skips_a_link_created_meanwhile_under_another_spelling(
    tmp_path, monkeypatch
):
    import mempalace.palace_graph as pg

    tunnel_file = tmp_path / "tunnels.json"
    monkeypatch.setattr(pg, "_get_tunnel_file", lambda *a, **k: str(tunnel_file))
    monkeypatch.setattr(pg, "_legacy_tunnel_file", lambda: str(tmp_path / "legacy.json"))
    plan = {
        "tunnels": [
            {"entity": "src/main.py", "wing_a": "a", "wing_b": "b"},
            {"entity": "Router", "wing_a": "a", "wing_b": "b"},
            {"entity": "Router", "wing_a": "b", "wing_b": "a"},  # repeats the row above
        ]
    }
    # While the plan waited for review, someone linked the same file.
    pg.create_tunnel("a", "entity:main.py", "b", "entity:main.py", label="x", kind="entity")
    assert apply_proposal(plan) == 1
    rooms = sorted(t["source"]["room"] for t in pg.list_tunnels())
    assert rooms == ["entity:Router", "entity:main.py"]


def test_prune_keeps_qualified_links_when_bare_alias_is_ambiguous():
    """A high-count bare filename must not erase two distinct qualified paths.

    Regression for the review finding on PR #2654 (F2): prune sorted by
    access_count, inserted bare ``CodeRouter.py`` first, then pairwise
    suffix-matched both ``src/models/CodeRouter.py`` and
    ``tests/fixtures/CodeRouter.py`` as its duplicates.
    """

    def tunnel(name, entity, count):
        return {
            "id": name,
            "kind": "entity",
            "access_count": count,
            "source": {"wing": "alpha", "room": "entity:" + entity},
            "target": {"wing": "beta", "room": "entity:" + entity},
        }

    rows = [
        tunnel("ambiguous", "CodeRouter.py", 10),
        tunnel("production", "src/models/CodeRouter.py", 5),
        tunnel("test-fixture", "tests/fixtures/CodeRouter.py", 3),
    ]
    kept, report = prune_tunnels(rows, {"alpha", "beta"})
    kept_ids = {r["id"] for r in kept}
    assert {"production", "test-fixture"} <= kept_ids, (
        "two distinct qualified connections were pruned by an ambiguous basename"
    )

    # Same acceptance when a qualified path has the highest count.
    rows_qualified_first = [
        tunnel("production", "src/models/CodeRouter.py", 10),
        tunnel("ambiguous", "CodeRouter.py", 5),
        tunnel("test-fixture", "tests/fixtures/CodeRouter.py", 3),
    ]
    kept2, _ = prune_tunnels(rows_qualified_first, {"alpha", "beta"})
    assert {"production", "test-fixture"} <= {r["id"] for r in kept2}

    # Unambiguous bare + one qualified path still collapses to one link.
    alone = [
        tunnel("bare", "swim.zig", 10),
        tunnel("qualified", "src/swim.zig", 5),
    ]
    kept3, report3 = prune_tunnels(alone, {"alpha", "beta"})
    assert len(kept3) == 1
    assert report3["duplicates"] == 1


@pytest.mark.parametrize("basename", ["CodeRouter.py", "CodeRouter"])
def test_prune_keeps_nested_ambiguous_aliases_in_every_order(basename):
    """An intermediate suffix cannot hide two incompatible qualified hosts."""
    spellings = (
        basename,
        f"models/{basename}",
        f"src/models/{basename}",
        f"tests/models/{basename}",
    )
    for ordering in permutations(spellings):
        assert ambiguous_entity_spellings(ordering) == set(spellings[:2])
        rows = [
            {
                "id": spelling,
                "access_count": len(ordering) - index,
                "source": {"wing": "alpha", "room": f"entity:{spelling}"},
                "target": {"wing": "beta", "room": f"entity:{spelling}"},
            }
            for index, spelling in enumerate(ordering)
        ]
        # Identical qualified endpoints still deduplicate, even when reversed.
        rows.append(
            {
                "id": "duplicate",
                "source": {"wing": "beta", "room": f"entity:{spellings[2]}"},
                "target": {"wing": "alpha", "room": f"entity:{spellings[2]}"},
            }
        )
        kept, report = prune_tunnels(rows, {"alpha", "beta"})
        assert {row["id"] for row in kept} == set(spellings)
        assert report["duplicates"] == report["removed"] == 1


def test_prune_collapses_an_unambiguous_suffix_chain_in_every_order():
    spellings = ("CodeRouter.py", "models/CodeRouter.py", "src/models/CodeRouter.py")
    for ordering in permutations(spellings):
        assert ambiguous_entity_spellings(ordering) == set()
        rows = [
            {
                "id": spelling,
                "source": {"wing": "alpha", "room": f"entity:{spelling}"},
                "target": {"wing": "beta", "room": f"entity:{spelling}"},
            }
            for spelling in ordering
        ]
        kept, report = prune_tunnels(rows, {"alpha", "beta"})
        assert [row["id"] for row in kept] == [ordering[0]]
        assert report["duplicates"] == report["removed"] == 2


def test_cmd_tunnels_prune_keeps_rows_the_readers_ignore(tmp_path, monkeypatch, capsys):
    from mempalace import cli, palace_graph

    palace = tmp_path / "palace"
    palace.mkdir()
    path = tmp_path / "tunnels.json"
    good = {
        "id": "good",
        "source": {"wing": "alpha", "room": "r"},
        "target": {"wing": "beta", "room": "r"},
    }
    dangling = {**good, "id": "dangling", "target": {"wing": "gone", "room": "r"}}
    half = {"id": "half", "source": {"wing": "alpha", "room": "r"}}
    path.write_text(json.dumps([None, half, dangling, good]), encoding="utf-8")
    monkeypatch.setattr(cli, "_wings_from_sqlite", lambda *a: {"alpha", "beta"})
    args = Namespace(tunnels_action="prune", palace=str(palace), yes=True)

    def fail(*a, **k):
        raise PermissionError(13, "Permission denied", str(path))

    before = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(palace_graph, "_save_tunnels", fail)
        with pytest.raises(SystemExit) as exit_info:
            cli.cmd_tunnels(args)
    assert exit_info.value.code == 1
    assert "Nothing removed" in capsys.readouterr().out
    assert path.read_bytes() == before

    cli.cmd_tunnels(args)
    assert "Removed 1." in capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8")) == [good, None, half]


def test_cmd_tunnels_apply_reports_a_refused_write(tmp_path, monkeypatch, capsys):
    from mempalace import cli

    palace = tmp_path / "palace"
    palace.mkdir()
    path = tmp_path / "tunnels.json"
    path.write_text("{broken", encoding="utf-8")
    config = MempalaceConfig(palace_path=str(palace))
    save_proposal(config, propose_tunnels(HALLWAYS, WINGS))
    monkeypatch.setattr(cli, "_wings_from_sqlite", lambda *a: WINGS)
    with pytest.raises(SystemExit) as exit_info:
        cli.cmd_tunnels(Namespace(tunnels_action="propose", palace=str(palace), yes=True, max=60))
    assert exit_info.value.code == 1
    assert str(path) in capsys.readouterr().out
