"""MCP room-graph reads after drawer changes in the same process."""

from unittest.mock import patch

import pytest
from _mcp_server_helpers import _patch_mcp_server

import mempalace.palace_graph as palace_graph


@pytest.fixture(params=["chroma", "sqlite_exact"])
def server(request, monkeypatch, config, kg):
    """Keep the writer lease between calls, as the writable HTTP server does."""
    from mempalace import mcp_server

    monkeypatch.setenv("MEMPALACE_BACKEND_EXPLICIT", request.param)
    _patch_mcp_server(monkeypatch, config, kg)
    acquired, reason = mcp_server._acquire_mcp_writer_lock()
    assert acquired, reason
    try:
        assert mcp_server.tool_add_drawer("project", "design", "first")["success"]
        yield mcp_server
    finally:
        mcp_server._release_mcp_writer_lock()
        palace_graph.invalidate_graph_cache()


def _rooms(server):
    return [item["room"] for item in server.tool_traverse_graph("design")]


def test_room_graph_tracks_add_move_and_partial_bulk_delete(server):
    assert server.tool_find_tunnels() == []
    added = server.tool_add_drawer("notes", "design", "second")
    assert added["success"]
    assert server.tool_graph_stats()["passive_tunnel_rooms"] == 1
    assert [item["room"] for item in server.tool_find_tunnels()] == ["design"]

    drawer_id = added["drawer_id"]
    assert server.tool_update_drawer(drawer_id, wing="project", room="plans")["success"]
    assert server.tool_find_tunnels() == []
    assert _rooms(server) == ["design", "plans"]

    deleted = server.tool_delete_drawers(["absent", drawer_id])
    assert (deleted["deleted"], deleted["errors"]) == (1, 1)
    assert _rooms(server) == ["design"]


def test_warm_reads_and_writes_do_not_rescan_the_graph(server):
    with patch.object(
        palace_graph, "_try_sqlite_nodes_edges", wraps=palace_graph._try_sqlite_nodes_edges
    ) as scan:
        assert server.tool_find_tunnels() == []
        replay = server.tool_add_drawer("project", "design", "first")
        assert replay["reason"] == "already_exists"
        assert server.tool_traverse_graph("design")[0]["count"] == 1
        assert server.tool_add_drawer("project", "plans", "second")["success"]
        assert scan.call_count == 1


@pytest.mark.parametrize("split", [False, True], ids=["single", "chunked"])
def test_diary_write_refreshes_the_room_graph(server, split):
    assert len(server.tool_traverse_graph("design")) == 1
    entry = "d" * (server._config.chunk_size + 1) if split else "note"
    result = server.tool_diary_write("agent", entry, wing="project")
    assert result["success"]
    walked = server.tool_traverse_graph("design")
    assert {item["room"]: item["count"] for item in walked} == {
        "design": 1,
        "diary": result["chunks"],
    }


def test_graph_refreshes_even_if_post_write_verification_fails(server, monkeypatch):
    assert len(server.tool_traverse_graph("design")) == 1
    # The upsert succeeds but its readback reports a missing ID.
    monkeypatch.setattr(server, "_get_result_ids", lambda result: [])
    failed = server.tool_add_drawer("project", "plans", "second")
    assert not failed["success"] and "not readable" in failed["error"]
    assert _rooms(server) == ["design", "plans"]


def _import_plans(server):
    # A direct import bypasses the server's write notifications.
    server._get_collection().add(
        ids=["imported"], documents=["second"], metadatas=[{"wing": "project", "room": "plans"}]
    )


def test_reconnect_forgets_a_warm_room_graph(server):
    assert len(server.tool_traverse_graph("design")) == 1
    _import_plans(server)
    assert server.tool_reconnect()["success"]
    assert _rooms(server) == ["design", "plans"]


@pytest.mark.parametrize("change", ["mcp", "direct", "delayed_snapshot"])
@pytest.mark.parametrize("client", [False, True], ids=["sqlite", "collection"])
def test_overlapping_scans_do_not_leave_stale_rooms(server, monkeypatch, client, change):
    if client:
        monkeypatch.setattr(server, "_graph_sqlite_reader", lambda: None)
    name = "_iter_all_metadata" if client else "_try_sqlite_nodes_edges"
    read = getattr(palace_graph, name)

    def read_then_write(*args):
        monkeypatch.setattr(palace_graph, name, read)
        assert not palace_graph._graph_cache_lock.locked()
        if change == "delayed_snapshot":
            # The first scan starts earlier but reaches storage last.
            assert _rooms(server) == ["design"]
            _import_plans(server)
            return read(*args)

        # This time the first scan already has the old snapshot.
        rows = list(read(*args)) if client else read(*args)
        if change == "mcp":
            assert server.tool_add_drawer("project", "plans", "second")["success"]
        else:
            _import_plans(server)
            # No notification here. Only the second scan sees the new room.
            assert _rooms(server) == ["design", "plans"]
        return rows

    monkeypatch.setattr(palace_graph, name, read_then_write)
    assert _rooms(server) == (["design", "plans"] if change == "delayed_snapshot" else ["design"])
    assert _rooms(server) == ["design", "plans"]
