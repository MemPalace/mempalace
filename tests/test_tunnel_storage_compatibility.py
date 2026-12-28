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
    rows = [None, "private-marker", {}, {"id": "missing-endpoints"}, VALID_TUNNEL]
    path.write_text(json.dumps(rows))
    before = path.read_bytes()
    # A write gets every row, so that saving the list cannot drop one.
    expected = rows if for_write else [VALID_TUNNEL]
    assert palace_graph._load_tunnels(cfg, for_write=for_write) == expected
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


BAD_ROWS = [None, 42, "caf\u00e9", [], {"unknown_legacy_record": True}, {"id": 12}]


@pytest.mark.parametrize("batched", [False, True])
def test_tunnel_writes_keep_malformed_neighbors_in_place(tmp_path, batched):
    cfg = _config(tmp_path)
    path = Path(cfg.tunnel_file)
    path.write_text(json.dumps([*BAD_ROWS, VALID_TUNNEL, "tail"]))

    def create(label):
        ends = ("alpha", "topic:n", "beta", "topic:n")
        if not batched:
            return palace_graph.create_tunnel(*ends, label=label, kind="topic", config=cfg)
        with palace_graph.tunnel_batch(cfg):
            return palace_graph.create_tunnel(*ends, label=label, kind="topic", config=cfg)

    create("first")
    created = create("second")
    assert json.loads(path.read_text(encoding="utf-8")) == [
        *BAD_ROWS,
        VALID_TUNNEL,
        "tail",
        created,
    ]
    palace_graph.delete_tunnel("kept", config=cfg)
    assert json.loads(path.read_text(encoding="utf-8")) == [*BAD_ROWS, "tail", created]


def test_create_does_not_reuse_a_malformed_row_with_the_same_id(tmp_path):
    cfg = _config(tmp_path)
    path = Path(cfg.tunnel_file)
    ends = ("alpha", "topic:n", "beta", "topic:n")
    half = {"id": palace_graph._canonical_tunnel_id(*ends), "source": {"wing": "alpha"}}
    path.write_text(json.dumps([half]))
    created = palace_graph.create_tunnel(*ends, kind="topic", config=cfg)
    assert json.loads(path.read_text(encoding="utf-8")) == [half, created]
    assert palace_graph.list_tunnels(config=cfg) == [created]


def test_delete_by_id_removes_a_malformed_row_and_nothing_else(tmp_path):
    cfg = _config(tmp_path)
    path = Path(cfg.tunnel_file)
    path.write_text(json.dumps([None, {"id": "half"}, {}, VALID_TUNNEL]))
    palace_graph.delete_tunnel("half", config=cfg)
    assert json.loads(path.read_text(encoding="utf-8")) == [None, {}, VALID_TUNNEL]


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
