"""Read-only knowledge graph diffs over the full and light MCP surfaces."""

import json
import sqlite3
from contextlib import closing

from mempalace import paths
from mempalace.knowledge_graph import KnowledgeGraph


def test_diff_is_discoverable_and_identical_in_read_only_mode(monkeypatch, tmp_path):
    from mempalace import mcp_light_server as light, mcp_server as mcp

    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path))
    monkeypatch.setattr(mcp, "_palace_flag_given", True)
    monkeypatch.setattr(mcp, "_READ_ONLY", True)
    with KnowledgeGraph(str(tmp_path / paths.KNOWLEDGE_GRAPH_FILENAME)) as kg:
        kg.add_triple("App", "uses", "A", valid_from="2026-04-16")
        args = {"since": "2026-04-16", "before": "2026-04-17", "limit": 1}
        expected = kg.diff(**args)

    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    tools = mcp.handle_request(request)["result"]["tools"]
    [tool] = [t for t in tools if t["name"] == "mempalace_kg_diff"]
    assert tool["annotations"]["readOnlyHint"] is True
    assert tool["inputSchema"]["required"] == ["since"]
    for send, name, params in [
        (mcp.handle_request, tool["name"], args),
        (light.handle_light_request, "palace_query", {"target": "kg_diff", **args}),
    ]:
        req = dict(request, method="tools/call", params={"name": name, "arguments": params})
        assert json.loads(send(req)["result"]["content"][0]["text"]) == expected
    assert "since" in mcp.tool_kg_diff(since="invalid")["error"]


def test_diff_does_not_create_or_upgrade_an_old_palace(monkeypatch, tmp_path):
    from mempalace import mcp_server as mcp

    monkeypatch.setenv("MEMPALACE_PALACE_PATH", str(tmp_path))
    monkeypatch.setattr(mcp, "_palace_flag_given", True)
    path = tmp_path / paths.KNOWLEDGE_GRAPH_FILENAME
    assert mcp.tool_kg_diff("2026-04-15", before="2026-04-17")["count"] == 0
    assert not path.exists()
    path.touch()
    assert mcp.tool_kg_diff("2026-04-15", before="2026-04-17")["count"] == 0
    assert path.stat().st_size == 0
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE entities (id TEXT PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE triples (id TEXT PRIMARY KEY, subject TEXT, predicate TEXT,
                                  object TEXT, valid_from TEXT, valid_to TEXT);
            INSERT INTO entities VALUES ('s','App'), ('o','A');
            INSERT INTO triples VALUES ('t','s','uses','o','2026-04-15',NULL);
            INSERT INTO triples VALUES ('u','s','owns','o',NULL,NULL);
        """)
    original = path.read_bytes()
    result = mcp.tool_kg_diff("2026-04-15", before="2026-04-17")
    assert [a["triple_id"] for a in result["added"]] == ["t"]
    assert path.read_bytes() == original
