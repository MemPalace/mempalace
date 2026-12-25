"""MCP hallway reads and deletes stay in the explicitly selected Palace."""

from pathlib import Path

import pytest

from mempalace import config as config_module, hallways
from mempalace.config import MempalaceConfig


@pytest.fixture
def selected_and_ambient(tmp_path, monkeypatch):
    from mempalace import mcp_server

    a = MempalaceConfig(config_dir=tmp_path / "cfg-a", palace_path=tmp_path / "a" / "palace")
    b = MempalaceConfig(config_dir=tmp_path / "cfg-b", palace_path=tmp_path / "b" / "palace")
    for cfg, label in ((a, "A"), (b, "B")):
        hallways._save_hallways(
            [
                {"id": "shared", "wing": "alpha", "label": label, "co_occurrence_count": 9},
                {"id": "second", "wing": "alpha", "label": label, "co_occurrence_count": 3},
                {"id": "other-wing", "wing": "beta", "label": label, "co_occurrence_count": 8},
            ],
            config=cfg,
        )
    monkeypatch.setattr(mcp_server, "_config", a)
    monkeypatch.setattr(config_module, "MempalaceConfig", lambda: b)
    return a, b


def test_list_hallways_pages_selected_palace_without_touching_ambient(selected_and_ambient):
    from mempalace import mcp_server

    _, b = selected_and_ambient
    ambient_file = Path(hallways._get_hallway_db(b))
    before = ambient_file.read_bytes()
    result = mcp_server.tool_list_hallways("alpha", limit=1, offset=1)
    assert result == {
        "hallways": [{"id": "second", "wing": "alpha", "label": "A", "co_occurrence_count": 3}],
        "total": 2,
        "count": 1,
        "offset": 1,
        "limit": 1,
    }
    assert ambient_file.read_bytes() == before


def test_delete_hallway_changes_only_selected_palace(selected_and_ambient):
    from mempalace import mcp_server

    a, b = selected_and_ambient
    ambient_file = Path(hallways._get_hallway_db(b))
    before = ambient_file.read_bytes()
    assert mcp_server.tool_delete_hallway("shared") == {"deleted": True}
    assert {row["id"] for row in hallways._load_hallways(a)} == {"second", "other-wing"}
    assert {row["id"] for row in hallways._load_hallways(b)} == {"shared", "second", "other-wing"}
    assert mcp_server.tool_delete_hallway("shared") == {"deleted": False}
    assert ambient_file.read_bytes() == before
