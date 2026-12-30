"""Selected-palace graph operations must never touch an ambient neighbor."""

from pathlib import Path

import pytest

from mempalace import palace_graph
from mempalace.config import MempalaceConfig


@pytest.fixture
def palaces(tmp_path, monkeypatch):
    a = MempalaceConfig(config_dir=tmp_path / "cfg-a", palace_path=tmp_path / "a" / "palace")
    b = MempalaceConfig(config_dir=tmp_path / "cfg-b", palace_path=tmp_path / "b" / "palace")
    for cfg, label in ((a, "A"), (b, "B")):
        palace_graph.create_tunnel(
            "alpha", "topic:x", "beta", "topic:x", label=label, kind="topic", config=cfg
        )
    monkeypatch.setattr(palace_graph, "MempalaceConfig", lambda: b)
    return a, b


def test_selected_tunnel_list_and_delete_preserve_ambient(palaces):
    a, b = palaces
    before = Path(b.tunnel_file).read_bytes()
    rows = palace_graph.list_tunnels(config=a)
    assert [r["label"] for r in rows] == ["A"]
    palace_graph.delete_tunnel(rows[0]["id"], config=a)
    assert palace_graph._load_tunnels(a) == []
    assert Path(b.tunnel_file).read_bytes() == before


def test_follow_already_honors_selected_config(palaces):
    a, b = palaces
    before = Path(b.tunnel_file).read_bytes()
    assert [r["label"] for r in palace_graph.follow_tunnels("alpha", "topic:x", config=a)] == ["A"]
    assert Path(b.tunnel_file).read_bytes() == before


def test_mcp_tunnel_reads_delete_and_record_use_selected_palace(palaces, monkeypatch):
    from mempalace import mcp_server

    a, b = palaces
    monkeypatch.setattr(mcp_server, "_config", a)
    monkeypatch.setattr(mcp_server, "_get_collection", lambda: object())
    monkeypatch.setattr(mcp_server, "_READ_ONLY", False)
    before = Path(b.tunnel_file).read_bytes()
    rows = mcp_server.tool_list_tunnels()
    assert [r["label"] for r in rows] == ["A"]
    assert [r["label"] for r in mcp_server.tool_follow_tunnels("alpha", "topic:x")] == ["A"]
    mcp_server.tool_delete_tunnel(rows[0]["id"])
    assert palace_graph._load_tunnels(a) == []
    assert Path(b.tunnel_file).read_bytes() == before


def test_mcp_create_passes_selected_config(palaces, monkeypatch):
    from mempalace import mcp_server

    a, _ = palaces
    seen = {}
    monkeypatch.setattr(mcp_server, "_config", a)

    def create(*args, **kwargs):
        seen.update(kwargs)
        return {"id": "new"}

    monkeypatch.setattr(mcp_server, "create_tunnel", create)
    assert mcp_server.tool_create_tunnel("a", "r", "b", "s") == {"id": "new"}
    assert seen["config"] is a
