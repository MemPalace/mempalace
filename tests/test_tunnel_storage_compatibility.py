"""Tunnel read views and complete-list writes preserve original storage."""

import json
from pathlib import Path

import pytest

from mempalace import palace_graph
from mempalace.config import MempalaceConfig


def _config(tmp_path):
    return MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")


VALID_TUNNEL = {
    "id": "kept",
    "source": {"wing": "alpha", "room": "topic:a"},
    "target": {"wing": "beta", "room": "topic:b"},
    "optional_legacy_metadata": {"kept": True},
}


@pytest.mark.parametrize("for_write", [False, True])
def test_tunnel_loader_filters_mixed_records_without_rewriting(tmp_path, caplog, for_write):
    cfg = _config(tmp_path)
    path = Path(cfg.tunnel_file)
    path.write_text(
        json.dumps([None, "private-marker", {}, {"id": "missing-endpoints"}, VALID_TUNNEL])
    )
    before = path.read_bytes()
    if for_write:
        with pytest.raises(OSError, match="refusing"):
            palace_graph._load_tunnels(cfg, for_write=True)
    else:
        assert palace_graph._load_tunnels(cfg) == [VALID_TUNNEL]
    assert path.read_bytes() == before
    assert "4" in caplog.text and str(path) in caplog.text
    assert "private-marker" not in caplog.text and "missing-endpoints" not in caplog.text


def test_tunnel_read_operations_preserve_mixed_bytes(tmp_path):
    cfg = _config(tmp_path)
    path = Path(cfg.tunnel_file)
    path.write_text(json.dumps([None, VALID_TUNNEL]))
    before = path.read_bytes()
    assert palace_graph.list_tunnels("alpha", config=cfg) == [VALID_TUNNEL]
    assert len(palace_graph.follow_tunnels("alpha", "topic:a", config=cfg, record=False)) == 1
    assert path.read_bytes() == before


def test_tunnel_write_refuses_to_purge_malformed_neighbors(tmp_path):
    cfg = _config(tmp_path)
    path = Path(cfg.tunnel_file)
    record = {
        "id": "present",
        "source": {"wing": "a", "room": "r"},
        "target": {"wing": "b", "room": "r"},
        "unknown": {"keep": "exact"},
    }
    path.write_text(json.dumps([None, {"unknown_legacy_record": True}, record], indent=2))
    before = path.read_bytes()
    with pytest.raises(OSError, match="refusing"):
        palace_graph.delete_tunnel("present", config=cfg)
    assert path.read_bytes() == before
    assert palace_graph.list_tunnels(config=cfg) == [record]


def test_missing_tunnel_delete_keeps_original_mixed_bytes(tmp_path):
    cfg = MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")
    path = Path(cfg.tunnel_file)
    path.write_text(
        json.dumps(
            [
                None,
                {
                    "id": "kept",
                    "source": {"wing": "a", "room": "r"},
                    "target": {"wing": "b", "room": "r"},
                },
            ]
        )
    )
    before = path.read_bytes()
    palace_graph.delete_tunnel("missing", config=cfg)
    assert path.read_bytes() == before
