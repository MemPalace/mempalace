"""Graph stats fallback must use the explicitly selected Palace."""

import json
from pathlib import Path

from mempalace import palace_graph as graph
from mempalace.config import MempalaceConfig


def record(name="valid"):
    return {
        "id": name,
        "source": {"wing": "a", "room": "one"},
        "target": {"wing": "b", "room": "two"},
        "unknown": {"keep": [1, 2]},
    }


def setup_file(tmp_path, raw):
    cfg = MempalaceConfig(config_dir=tmp_path / "config", palace_path=tmp_path / "palace")
    path = Path(cfg.tunnel_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return cfg, path


def test_graph_stats_fallback_uses_selected_palace(tmp_path, monkeypatch):
    from mempalace import mcp_server as mcp

    a, pa = setup_file(tmp_path / "a", json.dumps([record()]).encode())
    b, pb = setup_file(tmp_path / "b", json.dumps([record(), record("second")]).encode())
    before = (pa.read_bytes(), pb.read_bytes())
    monkeypatch.setattr(mcp, "_config", a)
    monkeypatch.setattr(graph, "MempalaceConfig", lambda: b)
    monkeypatch.setattr(mcp, "_sqlite_graph_stats", lambda: None)
    monkeypatch.setattr(mcp, "_get_collection", lambda: object())
    monkeypatch.setattr(graph, "build_graph", lambda *a, **k: ({}, []))
    assert mcp.tool_graph_stats()["explicit_tunnels"] == 1
    assert (pa.read_bytes(), pb.read_bytes()) == before
