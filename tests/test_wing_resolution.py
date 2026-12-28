"""Project-to-wing resolution: the pure resolver and its MCP surface (#3245)."""

import json
import os

import chromadb
import pytest
from _mcp_server_helpers import _patch_mcp_server

from mempalace.config import canonical_wing
from mempalace.wing_resolution import MAX_PROJECT_ALIASES, resolve_project_wing


def test_renamed_project_reuses_its_earlier_wing():
    result = resolve_project_wing(
        "Research", aliases=["Field Notes"], known=["field_notes", "recipes"]
    )
    assert result == {
        "wing": "field_notes",
        "reason": "existing",
        "exists": True,
        "stored_as": ["field_notes"],
        "conflicts": [],
    }


def test_two_distinct_matches_are_returned_without_a_choice():
    result = resolve_project_wing(
        "Research", aliases=["Field Notes"], known=["research", "field_notes"]
    )
    assert result["wing"] is None
    assert result["reason"] == "ambiguous"
    assert result["exists"] is False
    assert result["conflicts"] == [
        {"wing": "research", "stored_as": ["research"], "matched_by": ["Research"]},
        {"wing": "field_notes", "stored_as": ["field_notes"], "matched_by": ["Field Notes"]},
    ]


def test_no_match_suggests_a_name():
    result = resolve_project_wing("My New-App", aliases=["Old"], known=["recipes"])
    assert (result["wing"], result["reason"]) == ("my_new_app", "suggested")
    assert result["exists"] is False
    assert result["stored_as"] == result["conflicts"] == []


@pytest.mark.parametrize("project", ["wing__demo", "wing_.demo", "wing_'demo"])
def test_suggested_name_is_usable_after_removing_the_legacy_prefix(project):
    result = resolve_project_wing(project)
    assert (result["wing"], result["reason"]) == ("demo", "suggested")
    assert canonical_wing(result["wing"]) == result["wing"]
    # Once the suggested wing is stored, the same project finds it again.
    for stored in ("demo", "wing_demo", "Demo"):
        assert resolve_project_wing(project, known=[stored])["stored_as"] == [stored]


@pytest.mark.parametrize("stored", ["wing__demo", "Wing__Demo", "wing_.demo"])
def test_stored_name_with_a_separator_after_the_prefix_is_kept(stored):
    result = resolve_project_wing(stored, known=[stored])
    assert (result["wing"], result["reason"]) == (stored.lower(), "existing")
    assert canonical_wing(result["wing"]) == result["wing"]
    # Reads and writes keep `demo` and `wing__demo` apart, so this does too.
    assert resolve_project_wing("demo", known=[stored])["reason"] == "suggested"


@pytest.mark.parametrize(
    "known, exists", [(["field_notes"], False), (["field_notes", "lab"], True)]
)
def test_explicit_wing_wins_and_still_reports_other_matches(known, exists):
    result = resolve_project_wing("Field Notes", wing="Lab", known=known)
    assert (result["wing"], result["reason"], result["exists"]) == ("lab", "explicit", exists)
    assert [c["wing"] for c in result["conflicts"]] == ["field_notes"]


def test_explicit_wing_settles_an_ambiguous_match():
    result = resolve_project_wing(
        "Research", wing="research", aliases=["Field Notes"], known=["research", "field_notes"]
    )
    assert result["wing"] == "research"
    assert [c["wing"] for c in result["conflicts"]] == ["field_notes"]


@pytest.mark.parametrize(
    "known, wing",
    [
        (["my_app", "wing_my_app", "my-app"], "my_app"),
        (["wing_my_app", "my-app"], "wing_my_app"),
        # A write to `my-app` files under `my_app`, so that is the usable name.
        (["my-app"], "my_app"),
        (["My App"], "my_app"),
    ],
)
def test_spellings_of_one_project_are_not_a_conflict(known, wing):
    result = resolve_project_wing("My App", aliases=["my-app", "wing_my_app"], known=known)
    assert (result["wing"], result["reason"]) == (wing, "existing")
    assert result["stored_as"] == sorted(known)
    assert result["conflicts"] == []
    assert canonical_wing(result["wing"]) == result["wing"]


def test_old_cursor_spelling_matches_only_without_a_closer_one():
    assert resolve_project_wing("my.app", known=["my_app"])["wing"] == "my_app"
    assert resolve_project_wing("my.app", known=["my_app", "my.app"])["wing"] == "my.app"
    both = resolve_project_wing("my.app", aliases=["my_app"], known=["my_app", "my.app"])
    assert both["reason"] == "ambiguous"


def test_similar_names_do_not_match():
    known = ["app", "my_app_v2", "research_archive"]
    assert resolve_project_wing("my_app", known=known)["reason"] == "suggested"
    assert resolve_project_wing("Research", known=known)["reason"] == "suggested"


def test_result_does_not_depend_on_the_order_of_known():
    names = ["wing_a_b", "a-b", "c", "wing_c"]
    results = [
        resolve_project_wing("a b", aliases=["c"], known=order) for order in (names, names[::-1])
    ]
    assert results[0] == results[1]


def test_a_single_string_alias_is_one_name():
    result = resolve_project_wing("Research", aliases="Field Notes", known=["field_notes", "f"])
    assert result["wing"] == "field_notes"


def test_non_string_and_unsluggable_stored_names_are_ignored():
    assert resolve_project_wing("a", known=[None, 3, "+++", "a"])["stored_as"] == ["a"]


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"project": " "}, "project must be a non-empty string"),
        ({"project": None}, "project must be a non-empty string"),
        ({"project": "+++"}, "project must contain a letter or a digit"),
        ({"project": "/home/me/app"}, "project must be a name, not a path"),
        ({"project": "C:\\src\\app"}, "project must be a name, not a path"),
        ({"project": "a", "aliases": ["b", 3]}, "aliases must be a non-empty string"),
        ({"project": "a", "aliases": ["b"] * (MAX_PROJECT_ALIASES + 1)}, "at most"),
        ({"project": "a", "wing": "../etc"}, "wing contains invalid path characters"),
    ],
)
def test_bad_hints_are_rejected(kwargs, message):
    with pytest.raises(ValueError, match=message):
        resolve_project_wing(**kwargs)


def _call(arguments):
    from mempalace.mcp_server import handle_request

    response = handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mempalace_list_wings", "arguments": arguments},
        }
    )
    return json.loads(response["result"]["content"][0]["text"])


@pytest.fixture
def server(monkeypatch, config, kg):
    _patch_mcp_server(monkeypatch, config, kg)
    from mempalace import mcp_server

    return mcp_server


class TestListWingsProject:
    def test_resolves_an_alias_to_the_stored_wing(self, server, seeded_collection):
        before = _call({})
        result = _call({"project": "Research", "aliases": ["Notes"]})
        assert result == {
            "project": "Research",
            "wing": "notes",
            "reason": "existing",
            "exists": True,
            "stored_as": ["notes"],
            "conflicts": [],
        }
        assert _call({}) == before

    def test_reports_a_conflict(self, server, seeded_collection):
        result = _call({"project": "project", "aliases": ["notes"]})
        assert result["wing"] is None
        assert [c["wing"] for c in result["conflicts"]] == ["project", "notes"]

    def test_suggestion_does_not_create_a_wing(self, server, seeded_collection):
        assert _call({"project": "Brand New"})["wing"] == "brand_new"
        assert set(_call({})["wings"]) == {"project", "notes"}

    def test_without_project_the_listing_is_unchanged(self, server, seeded_collection):
        expected = {"wings": {"project": 3, "notes": 1}}
        assert _call({}) == expected
        assert _call({"project": "", "wing": "", "aliases": []}) == expected

    @pytest.mark.parametrize("backend", ["chroma", "sqlite_exact"])
    def test_a_palace_without_a_database_gets_a_suggestion(
        self, server, monkeypatch, palace_path, backend
    ):
        monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", backend)
        assert "error" in _call({})
        result = _call({"project": "Research"})
        assert (result["wing"], result["reason"]) == ("research", "suggested")
        assert os.listdir(palace_path) == []

    def test_a_database_without_a_drawers_collection_gets_a_suggestion(self, server, palace_path):
        client = chromadb.PersistentClient(path=palace_path)
        client.close()
        assert _call({"project": "Research"})["reason"] == "suggested"

    def test_an_unreadable_database_is_an_error(self, server, monkeypatch, palace_path):
        with open(os.path.join(palace_path, "chroma.sqlite3"), "wb") as f:
            f.write(b"SQLite format 3\x00" + b"garbage" * 200)
        monkeypatch.setattr(server, "_list_wing_counts", lambda: {"error": "unreadable"})
        assert server.tool_list_wings(project="Research") == {"error": "unreadable"}

    def test_an_unreachable_remote_backend_is_an_error(self, server, monkeypatch):
        monkeypatch.setattr(server, "_selected_backend_name", lambda: "qdrant")
        monkeypatch.setattr(server, "_list_wing_counts", server._no_palace)
        assert server.tool_list_wings(project="Research") == server._no_palace()

    @pytest.mark.parametrize(
        ("backend", "database"),
        [("chroma", "chroma.sqlite3"), ("sqlite_exact", "sqlite_exact.sqlite3")],
    )
    def test_inaccessible_database_path_is_not_treated_as_absent(
        self, server, monkeypatch, palace_path, backend, database
    ):
        path = os.path.join(palace_path, database)
        stat = os.stat

        def restricted_stat(candidate, *args, **kwargs):
            if candidate == path:
                raise PermissionError(path)
            return stat(candidate, *args, **kwargs)

        error = {"error": "Backend open failed"}
        monkeypatch.setattr(server, "_selected_backend_name", lambda: backend)
        monkeypatch.setattr(server, "_list_wing_counts", lambda: error)
        monkeypatch.setattr(os, "stat", restricted_stat)
        assert server.tool_list_wings(project="Research") == error

    @pytest.mark.parametrize(
        "listed",
        [
            {"error": "Backend mismatch"},
            {"wings": {"recipes": 1}, "error": "database is locked", "partial": True},
        ],
    )
    def test_a_failed_read_is_an_error_not_a_suggestion(
        self, server, monkeypatch, seeded_collection, listed
    ):
        monkeypatch.setattr(server, "_list_wing_counts", lambda: listed)
        assert server.tool_list_wings(project="Research") == listed

    def test_bad_hints_are_refused_before_the_palace_is_read(self, server, monkeypatch):
        monkeypatch.setattr(server, "_list_wing_counts", lambda: pytest.fail("palace was read"))
        assert "not a path" in server.tool_list_wings(project="/home/me/app")["error"]
        assert "need a project" in server.tool_list_wings(wing="notes")["error"]
        assert "need a project" in server.tool_list_wings(aliases=["notes"])["error"]
