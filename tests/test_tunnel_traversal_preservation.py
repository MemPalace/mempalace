"""Traversal writes must preserve complete original tunnel storage."""

import json
from pathlib import Path

import pytest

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


@pytest.mark.parametrize("bad", [None, "legacy", {"id": "broken"}, {"id": 12}])
def test_traversal_keeps_malformed_records_unchanged(tmp_path, bad):
    raw = (json.dumps([record(), bad], indent=3) + "\n").encode()
    cfg, path = setup_file(tmp_path, raw)
    for wanted in ("absent", "broken"):
        assert graph.record_tunnel_traversal([wanted], config=cfg) == 0
        assert path.read_bytes() == raw
    assert graph.record_tunnel_traversal(["valid"], config=cfg) == 1
    saved = json.loads(path.read_bytes())
    assert saved[0]["access_count"] == 1 and saved[0]["unknown"] == {"keep": [1, 2]}
    assert saved[1:] == [bad]
    assert not list(path.parent.glob("*.corrupt-*"))


@pytest.mark.parametrize("raw", [b"{broken", b'{"legacy":true}', b"null"])
def test_traversal_unparsed_input_stays_in_place(tmp_path, raw):
    cfg, path = setup_file(tmp_path, raw)
    assert graph.record_tunnel_traversal(["valid"], config=cfg) == 0
    assert path.read_bytes() == raw
    assert not list(path.parent.glob("*.corrupt-*"))


@pytest.mark.parametrize("bom", [False, True])
def test_valid_traversal_and_noop_keep_unknown_fields(tmp_path, bom):
    raw = (b"\xef\xbb\xbf" if bom else b"") + json.dumps([record()]).encode()
    cfg, path = setup_file(tmp_path, raw)
    assert [r["id"] for r in graph.list_tunnels(config=cfg)] == ["valid"]
    assert path.read_bytes() == raw
    assert graph.record_tunnel_traversal([], config=cfg) == 0
    assert graph.record_tunnel_traversal(["absent"], config=cfg) == 0
    assert path.read_bytes() == raw
    assert graph.record_tunnel_traversal(["valid", "valid"], config=cfg) == 1
    saved = json.loads(path.read_bytes())
    assert saved[0]["unknown"] == {"keep": [1, 2]}
    assert saved[0]["access_count"] == 1


def test_delete_parses_once_and_preserves_noop_mixed_bytes(tmp_path, monkeypatch):
    cfg, path = setup_file(tmp_path, json.dumps([record(), record("second")]).encode())
    original = graph._read_json_for_update
    calls = []

    def read(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(graph, "_read_json_for_update", read)
    assert graph.delete_tunnel("valid", config=cfg) == {"deleted": "valid"}
    assert len(calls) == 1
    assert json.loads(path.read_bytes()) == [record("second")]
    raw = json.dumps([record(), None], indent=2).encode()
    path.write_bytes(raw)
    graph.delete_tunnel("absent", config=cfg)
    assert path.read_bytes() == raw
