"""Routing fixes keep installed unkeyed graph records visible."""

import json
from pathlib import Path
from types import SimpleNamespace

from mempalace import hallways
from mempalace.config import MempalaceConfig


def test_existing_graph_files_remain_selected_and_visible(tmp_path, monkeypatch):
    from mempalace import mcp_server

    parent = tmp_path / "existing"
    parent.mkdir()
    cfg = MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=parent / "palace")
    tunnel_file = parent / "tunnels.json"
    hallway_file = parent / "hallways.json"
    legacy_tunnel = {
        "id": "old-tunnel",
        "label": "kept",
        "source": {"wing": "alpha", "room": "room"},
        "target": {"wing": "beta", "room": "room"},
    }
    tunnel_file.write_text(json.dumps([legacy_tunnel]))
    legacy = SimpleNamespace(hallway_file=str(hallway_file))
    hallways._save_hallways(
        [{"id": "old-hallway", "wing": "alpha", "label": "kept", "co_occurrence_count": 3}],
        config=legacy,
    )
    database = Path(hallways._get_hallway_db(legacy))
    tunnel_before = tunnel_file.read_bytes()
    database_before = database.read_bytes()
    monkeypatch.setattr(mcp_server, "_config", cfg)
    assert cfg.tunnel_file == str(tunnel_file)
    assert cfg.hallway_file == str(hallway_file)
    assert mcp_server.tool_list_tunnels() == [legacy_tunnel]
    result = mcp_server.tool_list_hallways("alpha")
    assert result["total"] == 1
    assert result["hallways"][0]["id"] == "old-hallway"
    assert tunnel_file.read_bytes() == tunnel_before
    assert database.read_bytes() == database_before
    assert not list(parent.glob("tunnels-*.json"))
    assert not list(parent.glob("hallways-*.sqlite3"))
