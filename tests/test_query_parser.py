"""
test_query_parser.py — Unit tests for MemPalace Query and Command Parser.
"""

import pytest

from mempalace.query_parser import (
    QueryParseError,
    parse_coordinate_input,
    parse_exec_input,
    parse_query_input,
    tokenize_dsl,
)


class TestTokenizeDsl:
    def test_basic_tokens(self):
        tokens = tokenize_dsl("FIND auth tokens IN backend/auth LIMIT 5")
        assert tokens == ["FIND", "auth", "tokens", "IN", "backend/auth", "LIMIT", "5"]

    def test_quoted_strings_and_escapes(self):
        tokens = tokenize_dsl('FIND "exact phrase \\"with quotes\\"" IN wing_code')
        assert tokens == ["FIND", 'exact phrase "with quotes"', "IN", "wing_code"]

    def test_arrows_and_symbols(self):
        tokens = tokenize_dsl("KG ADD Alice -> loves -> chess")
        assert tokens == ["KG", "ADD", "Alice", "->", "loves", "->", "chess"]

        tokens2 = tokenize_dsl("KG SUPERSEDE Max -> grade: 6 => 7 AT 2026-09-01")
        assert tokens2 == [
            "KG",
            "SUPERSEDE",
            "Max",
            "->",
            "grade",
            ":",
            "6",
            "=>",
            "7",
            "AT",
            "2026-09-01",
        ]


class TestPalaceQueryParser:
    def test_search_shorthand(self):
        target, params = parse_query_input(
            "FIND oauth token refresh IN backend/auth LIMIT 5 SINCE 2026-01-01"
        )
        assert target == "search"
        assert params["query"] == "oauth token refresh"
        assert params["wing"] == "backend"
        assert params["room"] == "auth"
        assert params["limit"] == 5
        assert params["since"] == "2026-01-01"

    def test_search_with_quotes(self):
        target, params = parse_query_input(
            'SEARCH "sqlite concurrency deadlock" IN wing_core MAX_DIST 1.2'
        )
        assert target == "search"
        assert params["query"] == "sqlite concurrency deadlock"
        assert params["wing"] == "wing_core"
        assert params["max_distance"] == 1.2

        target, params = parse_query_input('FIND "status: active"')
        assert target == "search"
        assert params["query"] == "status: active"

    def test_search_keeps_lowercase_words_as_text(self):
        """Only the upper-case spelling of a PQL keyword is a keyword."""
        for text in [
            "notes in the auth service",
            "source of truth for the refund policy",
            "rate limit 5 requests per user",
            "context switch overhead in the runtime",
            "what strategy did we choose for the migration",
            "since the before state was lost",
        ]:
            target, params = parse_query_input(text)
            assert target == "search"
            assert params == {"query": text}, text

    def test_search_quoted_keyword_word_stays_text(self):
        target, params = parse_query_input('FIND "SOURCE" material for the audit')
        assert target == "search"
        assert params["query"] == "SOURCE material for the audit"
        assert "source_file" not in params

    def test_search_uppercase_keywords_still_filter(self):
        target, params = parse_query_input("auth notes IN backend LIMIT 5 SOURCE auth.py")
        assert target == "search"
        assert params["query"] == "auth notes"
        assert params["wing"] == "backend"
        assert params["limit"] == 5
        assert params["source_file"] == "auth.py"

    def test_taxonomy_and_wings(self):
        target, params = parse_query_input("TAXONOMY")
        assert target == "taxonomy"
        assert params == {}

        target, params = parse_query_input("TAXONOMY IN backend")
        assert target == "taxonomy"
        assert params == {"wing": "backend"}

        target, params = parse_query_input("WINGS")
        assert target == "wings"

        target, params = parse_query_input("ROOMS IN backend")
        assert target == "rooms"
        assert params == {"wing": "backend"}

    def test_drawer_and_drawers(self):
        target, params = parse_query_input("DRAWER drw_abc123")
        assert target == "drawer"
        assert params == {"drawer_id": "drw_abc123"}

        target, params = parse_query_input("DRAWERS IN backend/auth LIMIT 10 OFFSET 20")
        assert target == "drawers"
        assert params == {"wing": "backend", "room": "auth", "limit": 10, "offset": 20}

    def test_check_dup(self):
        target, params = parse_query_input('CHECK DUP "exact memory content" THRESHOLD 0.85')
        assert target == "check_duplicate"
        assert params == {"content": "exact memory content", "threshold": 0.85}

    def test_kg_query(self):
        target, params = parse_query_input("KG Alice AS OF 2026-04-01 DIRECTION outgoing")
        assert target == "kg_query"
        assert params == {"entity": "Alice", "as_of": "2026-04-01", "direction": "outgoing"}

        target, params = parse_query_input("KG Alice Smith AS OF 2026-04-01 DIRECTION outgoing")
        assert target == "kg_query"
        assert params == {"entity": "Alice Smith", "as_of": "2026-04-01", "direction": "outgoing"}

        target, params = parse_query_input("KG TIMELINE Bob")
        assert target == "kg_timeline"
        assert params == {"entity": "Bob"}

        target, params = parse_query_input("KG TIMELINE Alice Smith")
        assert target == "kg_timeline"
        assert params == {"entity": "Alice Smith"}

        target, params = parse_query_input("KG STATS")
        assert target == "kg_stats"

    def test_traverse_and_tunnels(self):
        target, params = parse_query_input("TRAVERSE auth-flow HOPS 3")
        assert target == "traverse"
        assert params == {"start_room": "auth-flow", "max_hops": 3}

        target, params = parse_query_input("TUNNELS BETWEEN wing_backend AND wing_frontend")
        assert target == "find_tunnels"
        assert params == {"wing_a": "wing_backend", "wing_b": "wing_frontend"}

        target, params = parse_query_input("FOLLOW backend/auth")
        assert target == "follow_tunnels"
        assert params == {"wing": "backend", "room": "auth"}

        target, params = parse_query_input("HALLWAYS IN wing_backend")
        assert target == "list_hallways"
        assert params == {"wing": "wing_backend"}

    def test_diary_read(self):
        target, params = parse_query_input("DIARY antigravity LAST 5 IN wing_proj")
        assert target == "diary_read"
        assert params == {"agent_name": "antigravity", "last_n": 5, "wing": "wing_proj"}

    def test_status_filed_settings_aaak(self):
        assert parse_query_input("STATUS")[0] == "status"
        assert parse_query_input("FILED")[0] == "filed"
        assert parse_query_input("SETTINGS")[0] == "settings"
        assert parse_query_input("AAAK SPEC")[0] == "aaak_spec"

    def test_structured_dict_passthrough(self):
        payload = {"target": "search", "query": "hello", "limit": 3}
        target, params = parse_query_input(payload)
        assert target == "search"
        assert params == {"query": "hello", "limit": 3}


class TestPalaceExecParser:
    def test_add_drawer(self):
        target, params = parse_exec_input(
            'ADD IN backend/auth "use jwt tokens" SOURCE auth.py ADDED_BY agent1'
        )
        assert target == "add_drawer"
        assert params["wing"] == "backend"
        assert params["room"] == "auth"
        assert params["content"] == "use jwt tokens"
        assert params["source_file"] == "auth.py"
        assert params["added_by"] == "agent1"

        target, params = parse_exec_input('ADD IN notes/day "status: active"')
        assert target == "add_drawer"
        assert params["content"] == "status: active"
        assert params["wing"] == "notes"
        assert params["room"] == "day"

    def test_update_and_delete_drawer(self):
        target, params = parse_exec_input(
            'UPDATE drw_123 CONTENT "new content" WING backend ROOM auth'
        )
        assert target == "update_drawer"
        assert params["drawer_id"] == "drw_123"
        assert params["content"] == "new content"

        target, params = parse_exec_input("DELETE DRAWER drw_123")
        assert target == "delete_drawer"
        assert params == {"drawer_id": "drw_123"}

        target, params = parse_exec_input("DELETE SOURCE /path/to/file COMMIT")
        assert target == "delete_by_source"
        assert params == {"source_file": "/path/to/file", "dry_run": False}

        target, params = parse_exec_input("UPDATE drw_1 CONTENT NASA")
        assert target == "update_drawer"
        assert params["drawer_id"] == "drw_1"
        assert params["content"] == "NASA"

        for quoted in ("00123", "true", "null"):
            target, params = parse_exec_input(f'UPDATE drw_1 CONTENT "{quoted}"')
            assert target == "update_drawer"
            assert params["content"] == quoted
            assert isinstance(params["content"], str)

    def test_update_content_keeps_backslash_escapes(self):
        target, params = parse_exec_input(
            r'UPDATE drw_1 CONTENT "path C:\new\table and regex \t\\d+"'
        )
        assert target == "update_drawer"
        assert params["content"] == "path C:\\new\\table and regex \\t\\d+"
        assert "\n" not in params["content"]
        assert "\t" not in params["content"]

    def test_add_and_diary_keep_space_runs(self):
        target, params = parse_exec_input("ADD IN notes/day keep   these    spaces")
        assert target == "add_drawer"
        assert params["content"] == "keep   these    spaces"

        target, params = parse_exec_input("DIARY WRITE ada keep   these    spaces")
        assert target == "diary_write"
        assert params["entry"] == "keep   these    spaces"

    def test_keywords_between_content_runs_are_not_stored(self):
        target, params = parse_exec_input("ADD hello  world IN w/r more words SOURCE x.md tail")
        assert target == "add_drawer"
        assert params["content"] == "hello  world more words tail"
        assert (params["wing"], params["room"], params["source_file"]) == ("w", "r", "x.md")

        _, params = parse_exec_input('ADD "quoted part" IN w/r trailing')
        assert params["content"] == "quoted part trailing"

        target, params = parse_exec_input("DIARY WRITE agent1 did a thing TOPIC work then more")
        assert target == "diary_write"
        assert params["entry"] == "did a thing then more"
        assert params["topic"] == "work"

    def test_update_content_keeps_trailing_zero_in_version(self):
        target, params = parse_exec_input("UPDATE drw_1 CONTENT 3.10")
        assert target == "update_drawer"
        assert params["content"] == "3.10"
        assert isinstance(params["content"], str)

        target, params = parse_exec_input("UPDATE drw_1 content:3.10")
        assert params["content"] == "3.10"

    def test_update_content_keeps_leading_zeros(self):
        target, params = parse_exec_input("UPDATE drw_1 CONTENT 007")
        assert target == "update_drawer"
        assert params["content"] == "007"
        assert isinstance(params["content"], str)

    def test_update_content_keeps_null_as_text(self):
        target, params = parse_exec_input("UPDATE drw_1 CONTENT null")
        assert target == "update_drawer"
        assert params["content"] == "null"
        assert isinstance(params["content"], str)

    def test_filter_values_still_coerce(self):
        target, params = parse_exec_input("MINE /repo MODE projects LIMIT 007")
        assert target == "mine"
        assert params["limit"] == 7
        assert isinstance(params["limit"], int)

    def test_structured_agent_name_plus_content_is_diary_write(self):
        action, params = parse_exec_input({"agent_name": "bot", "content": "observation"})
        assert action == "diary_write"
        assert params["agent_name"] == "bot"
        assert params.get("entry", params.get("content")) == "observation"

    def test_structured_drawer_id_plus_content_is_update(self):
        action, params = parse_exec_input({"drawer_id": "drw_1", "content": "replacement"})
        assert action == "update_drawer"
        assert params["drawer_id"] == "drw_1"
        assert params["content"] == "replacement"

    def test_mine_and_sync(self):
        target, params = parse_exec_input("MINE /path/to/repo MODE projects WING core LIMIT 100")
        assert target == "mine"
        assert params["source"] == "/path/to/repo"
        assert params["mode"] == "projects"
        assert params["wing"] == "core"
        assert params["limit"] == 100

        target, params = parse_exec_input("SYNC PROJECT /path/to/repo WING core APPLY")
        assert target == "sync"
        assert params["project"] == "/path/to/repo"
        assert params["wing"] == "core"
        assert params["apply"] is True

    def test_checkpoint(self):
        target, params = parse_exec_input(
            'CHECKPOINT {"items": [{"wing": "w", "room": "r", "content": "c"}]}'
        )
        assert target == "checkpoint"
        assert params == {"items": [{"wing": "w", "room": "r", "content": "c"}]}

        target, params = parse_exec_input({"items": [{"wing": "w", "room": "r", "content": "c"}]})
        assert target == "checkpoint"
        assert params == {"items": [{"wing": "w", "room": "r", "content": "c"}]}

    def test_kg_add_invalidate_supersede(self):
        target, params = parse_exec_input("KG ADD Max -> loves -> chess FROM 2026-01-01")
        assert target == "kg_add"
        assert params == {
            "subject": "Max",
            "predicate": "loves",
            "object": "chess",
            "valid_from": "2026-01-01",
        }

        target, params = parse_exec_input("KG INVALIDATE Max -> plays -> soccer ENDED 2026-05-01")
        assert target == "kg_invalidate"
        assert params == {
            "subject": "Max",
            "predicate": "plays",
            "object": "soccer",
            "ended": "2026-05-01",
        }

        target, params = parse_exec_input(
            {
                "action": "kg_invalidate",
                "subject": "Max",
                "predicate": "plays",
                "object": "soccer",
                "valid_to": "2020-01-01",
            }
        )
        assert target == "kg_invalidate"
        assert params["ended"] == "2020-01-01"
        assert "valid_to" not in params

        target, params = parse_exec_input("KG SUPERSEDE Max -> grade: 6 => 7 AT 2026-09-01")
        assert target == "kg_supersede"
        assert params == {
            "subject": "Max",
            "predicate": "grade",
            "old_object": "6",
            "new_object": "7",
            "at": "2026-09-01",
        }

        target, params = parse_exec_input("KG INVALIDATE Alice -> works_on -> Proj AT 2026-01-15")
        assert target == "kg_invalidate"
        assert params == {
            "subject": "Alice",
            "predicate": "works_on",
            "object": "Proj",
            "ended": "2026-01-15",
        }

        target, params = parse_exec_input("KG INVALIDATE Alice -> works_on -> Proj DATE 2026-01-15")
        assert target == "kg_invalidate"
        assert params == {
            "subject": "Alice",
            "predicate": "works_on",
            "object": "Proj",
            "ended": "2026-01-15",
        }

        target, params = parse_exec_input("KG SUPERSEDE Max -> grade: 6 => 7 DATE 2026-09-01")
        assert target == "kg_supersede"
        assert params == {
            "subject": "Max",
            "predicate": "grade",
            "old_object": "6",
            "new_object": "7",
            "at": "2026-09-01",
        }

        target, params = parse_exec_input("KG ADD Alice -> website -> https://example.com")
        assert target == "kg_add"
        assert params["object"] == "https://example.com"

        target, params = parse_exec_input('KG ADD Alice -> note -> "status: active"')
        assert target == "kg_add"
        assert params["object"] == "status: active"

        target, params = parse_exec_input('KG ADD Alice -> note -> "FROM"')
        assert target == "kg_add"
        assert params["object"] == "FROM"
        assert "valid_from" not in params

        target, params = parse_exec_input(
            "KG SUPERSEDE Max -> website: old => https://new.example AT 2026-01-01"
        )
        assert target == "kg_supersede"
        assert params["old_object"] == "old"
        assert params["new_object"] == "https://new.example"
        assert params["at"] == "2026-01-01"

        target, params = parse_exec_input(
            'KG SUPERSEDE Max -> note: stale => "status: active" AT 2026-01-01'
        )
        assert target == "kg_supersede"
        assert params["new_object"] == "status: active"

    def test_tunnel_create_and_delete(self):
        target, params = parse_exec_input(
            'TUNNEL CREATE backend/api -> db/schema LABEL "API to DB"'
        )
        assert target == "create_tunnel"
        assert params == {
            "source_wing": "backend",
            "source_room": "api",
            "target_wing": "db",
            "target_room": "schema",
            "label": "API to DB",
        }

        target, params = parse_exec_input("TUNNEL DELETE tun_456")
        assert target == "delete_tunnel"
        assert params == {"tunnel_id": "tun_456"}

        target, params = parse_exec_input("HALLWAY DELETE hlw_789")
        assert target == "delete_hallway"
        assert params == {"hallway_id": "hlw_789"}

    def test_diary_write(self):
        target, params = parse_exec_input(
            'DIARY WRITE antigravity TOPIC auth "SESSION|added auth module"'
        )
        assert target == "diary_write"
        assert params == {
            "agent_name": "antigravity",
            "entry": "SESSION|added auth module",
            "topic": "auth",
        }

        target, params = parse_exec_input('DIARY WRITE bot "topic: exact observation"')
        assert target == "diary_write"
        assert params == {
            "agent_name": "bot",
            "entry": "topic: exact observation",
        }

    def test_reconnect_and_settings(self):
        assert parse_exec_input("RECONNECT")[0] == "reconnect"
        target, params = parse_exec_input("SETTINGS SILENT_SAVE true DESKTOP_TOAST false")
        assert target == "hook_settings"
        assert params == {"silent_save": True, "desktop_toast": False}


class TestPalaceCoordinateParser:
    def test_task_create(self):
        cmd = (
            "TASK CREATE project:mempalace from:agent1 to:agent2 "
            'goal:"Fix memory leak" branch:fix/leak base:a1b2c3d4 done:"All tests pass"'
        )
        target, params = parse_coordinate_input(cmd)
        assert target == "task_create"
        assert params["project"] == "mempalace"
        assert params["from_agent"] == "agent1"
        assert params["to_agent"] == "agent2"
        assert params["goal"] == "Fix memory leak"
        assert params["branch"] == "fix/leak"
        assert params["base_commit"] == "a1b2c3d4"
        assert params["done"] == "All tests pass"

    def test_event_append_list_wait_ack(self):
        cmd = 'EVENT APPEND type:task.request stream:project/mempalace room:delegation from:agent1 to:agent2 body:"hello"'
        target, params = parse_coordinate_input(cmd)
        assert target == "event_append"
        assert params["type"] == "task.request"
        assert params["stream"] == "project/mempalace"
        assert params["room"] == "delegation"
        assert params["from_agent"] == "agent1"
        assert params["to_agent"] == "agent2"
        assert params["body"] == "hello"

        target, params = parse_coordinate_input(
            "EVENT LIST stream:project/mempalace to:agent1 since_id:evt_100 limit:20"
        )
        assert target == "event_list"
        assert params["stream"] == "project/mempalace"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["limit"] == 20

        target, params = parse_coordinate_input(
            "EVENT WAIT stream:project/mempalace correlation:task_1 timeout:5000"
        )
        assert target == "event_wait"
        assert params["stream"] == "project/mempalace"
        assert params["correlation_id"] == "task_1"
        assert params["timeout_ms"] == 5000

        # 'from:' in a list/wait query filters by writer; from_agent stays the caller's identity.
        target, params = parse_coordinate_input("EVENT LIST correlation:task_1 from:agent2")
        assert target == "event_list"
        assert params["writer"] == "agent2" and "from_agent" not in params
        target, params = parse_coordinate_input("EVENT WAIT correlation:task_1 from:agent2")
        assert target == "event_wait"
        assert params["writer"] == "agent2" and "from_agent" not in params

    def test_structured_from_filters_list_and_wait_by_writer(self):
        action, params = parse_coordinate_input({"action": "event_list", "from": "alice"})
        assert action == "event_list"
        assert params["writer"] == "alice"
        assert "from_agent" not in params
        assert "from" not in params

        action, params = parse_coordinate_input({"action": "event_wait", "from": "alice"})
        assert action == "event_wait"
        assert params["writer"] == "alice"
        assert "from_agent" not in params

        action, params = parse_coordinate_input(
            {"action": "inbox", "from": "alice", "writer": "bob"}
        )
        assert action == "event_list"
        assert params["writer"] == "bob"
        assert "from" not in params

        action, params = parse_coordinate_input(
            {
                "action": "event_append",
                "from": "alice",
                "type": "status",
                "stream": "s",
                "room": "r",
            }
        )
        assert action == "event_append"
        assert params["from_agent"] == "alice"
        assert "writer" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT LIST correlation:task_1", "from": "alice"}
        )
        assert action == "event_list"
        assert params["writer"] == "alice"
        assert params["correlation_id"] == "task_1"
        assert "from_agent" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT WAIT correlation:task_1", "from": "alice"}
        )
        assert action == "event_wait"
        assert params["writer"] == "alice"
        assert "from_agent" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT LIST from:bob", "from": "alice", "writer": "carol"}
        )
        assert action == "event_list"
        assert params["writer"] == "carol"

        action, params = parse_coordinate_input(
            {
                "command": "EVENT APPEND type:status stream:s room:r from:bob",
                "from": "alice",
            }
        )
        assert action == "event_append"
        assert params["from_agent"] == "alice"

        target, params = parse_coordinate_input(
            'EVENT ACK id:evt_123 from:agent1 status:applied body:"Done"'
        )
        assert target == "event_ack"
        assert params["event_id"] == "evt_123"
        assert params["from_agent"] == "agent1"
        assert params["status"] == "applied"
        assert params["body"] == "Done"

    def test_artifact_put_get_patch(self):
        target, params = parse_coordinate_input(
            'ARTIFACT PUT kind:patch created_by:agent1 content:"diff --git a/b"'
        )
        assert target == "artifact_put"
        assert params["kind"] == "patch"
        assert params["created_by"] == "agent1"
        assert params["content"] == "diff --git a/b"

        target, params = parse_coordinate_input("ARTIFACT GET art_999")
        assert target == "artifact_get"
        assert params["artifact_id"] == "art_999"

        target, params = parse_coordinate_input(
            'PATCH SUBMIT stream:project/mempalace from:agent1 diff:"diff content"'
        )
        assert target == "patch_submit"
        assert params["stream"] == "project/mempalace"
        assert params["from_agent"] == "agent1"
        assert params["content"] == "diff content"

    def test_mesh_peers(self):
        assert parse_coordinate_input("MESH PEERS")[0] == "mesh_peers"
        assert parse_coordinate_input("PEERS")[0] == "mesh_peers"

    def test_structured_dict_with_embedded_dsl_keywords(self):
        for kw in [
            "DRAWERS IN backend/auth",
            "FOLLOW backend/auth",
            "FILED",
            "SETTINGS",
            "AAAK SPEC",
        ]:
            target, params = parse_query_input({"query": kw})
            assert target in ("drawers", "follow_tunnels", "filed", "settings", "aaak_spec")

    def test_structured_target_aliases(self):
        assert parse_query_input({"target": "rooms", "wing": "core"}) == ("rooms", {"wing": "core"})
        assert parse_query_input({"target": "drawers", "wing": "core"}) == (
            "drawers",
            {"wing": "core"},
        )
        assert parse_query_input({"target": "graph_stats"}) == ("graph_stats", {})
        assert parse_query_input({"target": "kg_stats"}) == ("kg_stats", {})
        assert parse_query_input({"target": "list_tunnels", "wing": "core"}) == (
            "list_tunnels",
            {"wing": "core"},
        )
        assert parse_query_input({"target": "find_tunnels", "wing_a": "a", "wing_b": "b"}) == (
            "find_tunnels",
            {"wing_a": "a", "wing_b": "b"},
        )
        assert parse_query_input({"target": "list_hallways"}) == ("list_hallways", {})

    def test_structured_search_keeps_limit(self):
        target, params = parse_query_input({"query": "hello", "limit": 5})
        assert target == "search"
        assert params["query"] == "hello"
        assert params["limit"] == 5

    def test_event_list_since_timestamp_is_not_an_event_id(self):
        target, params = parse_coordinate_input("EVENT LIST stream:project/x since:2026-09-01")
        assert target == "event_list"
        assert params["since_created_at"] == "2026-09-01"
        assert "since_event_id" not in params

    def test_event_list_since_id_still_maps(self):
        target, params = parse_coordinate_input("EVENT LIST since_id:evt_100")
        assert params["since_event_id"] == "evt_100"

    def test_event_list_bare_since_rejects_non_id_non_date(self):
        with pytest.raises(QueryParseError, match="since"):
            parse_coordinate_input("EVENT LIST since:yesterday")

    def test_coordinate_dict_merges_command_and_limit(self):
        action, params = parse_coordinate_input(
            {"command": "EVENT LIST stream:project/x", "limit": 10}
        )
        assert action == "event_list"
        assert params["stream"] == "project/x"
        assert params["limit"] == 10

    def test_event_type_alias_becomes_type(self):
        action, params = parse_coordinate_input(
            {
                "event_type": "task.request",
                "stream": "project/x",
                "room": "tasks",
                "from_agent": "a",
            }
        )
        assert action == "event_append"
        assert params["type"] == "task.request"
        assert "event_type" not in params

    def test_structured_patch_diff_maps_to_content(self):
        action, params = parse_coordinate_input(
            {
                "action": "patch_submit",
                "diff": "diff --git a/b",
                "from_agent": "a",
                "stream": "project/x",
            }
        )
        assert action == "patch_submit"
        assert params["content"] == "diff --git a/b"
        assert "diff" not in params

    def test_inbox_dsl_and_shorthand_ordering(self):
        action, params = parse_coordinate_input("INBOX to:agent1")
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["order"] == "desc"
        assert params["preview"] is True

        action, params = parse_coordinate_input("EVENT INBOX stream:project/x")
        assert action == "event_list"
        assert params["stream"] == "project/x"
        assert params["order"] == "desc"
        assert params["preview"] is True

        action, params = parse_coordinate_input("EVENT LIST to:agent1 DESC PREVIEW")
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["order"] == "desc"
        assert params["preview"] is True

        for flag in ("LATEST", "RECENT", "TAIL"):
            action, params = parse_coordinate_input(f"EVENT LIST to:agent1 {flag}")
            assert action == "event_list"
            assert params["order"] == "desc"

        for flag in ("ASC", "HEAD", "OLDEST", "FROM_START"):
            action, params = parse_coordinate_input(f"EVENT LIST to:agent1 {flag}")
            assert action == "event_list"
            assert params["order"] == "asc"

    def test_order_case_insensitivity_and_structured_inbox(self):
        action, params = parse_coordinate_input("EVENT LIST to:agent1 ORDER DESC")
        assert action == "event_list"
        assert params["order"] == "desc"

        action, params = parse_coordinate_input("EVENT LIST to:agent1 ORDER ASC")
        assert action == "event_list"
        assert params["order"] == "asc"

        action, params = parse_coordinate_input(
            {"action": "event_list", "order": "DESC", "to_agent": "agent1"}
        )
        assert action == "event_list"
        assert params["order"] == "desc"

        action, params = parse_coordinate_input({"action": "inbox", "to_agent": "agent1"})
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["order"] == "desc"
        assert params["preview"] is True

    def test_bare_flags_do_not_pollute_keyword_values(self):
        from mempalace.query_parser import parse_exec_input

        target, params = parse_exec_input("UPDATE drw_1 CONTENT HEAD")
        assert target == "update_drawer"
        assert params["drawer_id"] == "drw_1"
        assert params["content"] == "HEAD"

        target, params = parse_coordinate_input(
            "TASK CREATE project:p from:f to:t goal:RECENT branch:b base:c done:d"
        )
        assert target == "task_create"
        assert params["goal"] == "RECENT"

        target, params = parse_coordinate_input(
            "TASK CREATE project:p from:f to:t goal:DESC branch:b base:c done:d"
        )
        assert target == "task_create"
        assert params["goal"] == "DESC"

    def test_inbox_explicit_shorthand_order_override(self):
        action, params = parse_coordinate_input("EVENT INBOX to:agent1 ASC")
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["order"] == "asc"
        assert params["preview"] is True

        action, params = parse_coordinate_input("EVENT INBOX to:agent1 HEAD")
        assert action == "event_list"
        assert params["order"] == "asc"
        assert params["preview"] is True

        action, params = parse_coordinate_input("INBOX to:agent1 ASC")
        assert action == "event_list"
        assert params["order"] == "asc"
        assert params["preview"] is True

        action, params = parse_coordinate_input("EVENT INBOX to:agent1 DESC")
        assert action == "event_list"
        assert params["order"] == "desc"
        assert params["preview"] is True

    def test_wrapped_coordinate_sibling_overrides(self):
        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX to:agent1", "order": "asc", "preview": False}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["order"] == "asc"
        assert params["preview"] is False

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX to:agent1", "to": "agent2", "limit": 10}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent2"
        assert params["limit"] == 10
        assert params["order"] == "desc"
        assert params["preview"] is True

        action, params = parse_coordinate_input({"command": "EVENT LIST", "order": "HEAD"})
        assert action == "event_list"
        assert params["order"] == "asc"

    def test_event_list_filters_consume_ordering_words(self):
        action, params = parse_coordinate_input("EVENT LIST TYPE recent")
        assert action == "event_list"
        assert params["type"] == "recent"
        assert "order" not in params

        action, params = parse_coordinate_input('EVENT LIST TYPE "recent"')
        assert action == "event_list"
        assert params["type"] == "recent"

        action, params = parse_coordinate_input("EVENT LIST TO head")
        assert action == "event_list"
        assert params["to_agent"] == "head"
        assert "order" not in params

        action, params = parse_coordinate_input("EVENT LIST STREAM desc")
        assert action == "event_list"
        assert params["stream"] == "desc"
        assert "order" not in params

        action, params = parse_coordinate_input("EVENT LIST TOPIC latest")
        assert action == "event_list"
        assert params["topic"] == "latest"

        action, params = parse_coordinate_input("EVENT LIST STATUS recent")
        assert action == "event_list"
        assert params["status"] == "recent"

        action, params = parse_coordinate_input("EVENT LIST TO_AGENT HEAD")
        assert action == "event_list"
        assert params["to_agent"] == "HEAD"
        assert "order" not in params

        action, params = parse_coordinate_input("EVENT LIST FROM_AGENT HEAD")
        assert action == "event_list"
        assert params["from_agent"] == "HEAD"
        assert "order" not in params

        action, params = parse_coordinate_input("EVENT LIST CORRELATION_ID task_1")
        assert action == "event_list"
        assert params["correlation_id"] == "task_1"

    def test_inbox_cursor_preserves_chronological_order(self):
        action, params = parse_coordinate_input("EVENT INBOX to:agent1 since_id:evt_100")
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["preview"] is True
        assert "order" not in params

        action, params = parse_coordinate_input(
            {"action": "inbox", "to_agent": "agent1", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["preview"] is True
        assert "order" not in params

        action, params = parse_coordinate_input("EVENT INBOX to:agent1 since_id:evt_100 DESC")
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["order"] == "desc"
        assert params["preview"] is True

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX to:agent1", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["preview"] is True
        assert "order" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX to:agent1", "since_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["preview"] is True
        assert "order" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX to:agent1", "since_event_id": "evt_100", "order": "desc"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["order"] == "desc"
        assert params["preview"] is True

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX to:agent1 DESC", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "agent1"
        assert params["since_event_id"] == "evt_100"
        assert params["order"] == "desc"
        assert params["preview"] is True

    def test_wrapped_inbox_filter_values_not_treated_as_order_flags(self):
        # Filtering by a type named "recent" must not be mistaken for an explicit DESC order flag
        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX TYPE recent", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["type"] == "recent"
        assert params["since_event_id"] == "evt_100"
        assert params["preview"] is True
        assert "order" not in params
        assert "_implicit_inbox_order" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX STREAM desc", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["stream"] == "desc"
        assert params["since_event_id"] == "evt_100"
        assert "order" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX TOPIC latest", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["topic"] == "latest"
        assert "order" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX TO head", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "head"
        assert "order" not in params

        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX TO_AGENT HEAD", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["to_agent"] == "HEAD"
        assert "order" not in params

        # Explicit order inside command must still be preserved
        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX TYPE recent DESC", "since_event_id": "evt_100"}
        )
        assert action == "event_list"
        assert params["type"] == "recent"
        assert params["since_event_id"] == "evt_100"
        assert params["order"] == "desc"

        # Explicit sibling order must still be preserved
        action, params = parse_coordinate_input(
            {"command": "EVENT INBOX TYPE recent", "since_event_id": "evt_100", "order": "desc"}
        )
        assert action == "event_list"
        assert params["type"] == "recent"
        assert params["since_event_id"] == "evt_100"
        assert params["order"] == "desc"

        # Cursorless inbox retains default order="desc"
        action, params = parse_coordinate_input({"command": "EVENT INBOX TYPE recent"})
        assert action == "event_list"
        assert params["type"] == "recent"
        assert params["order"] == "desc"
        assert "_implicit_inbox_order" not in params
