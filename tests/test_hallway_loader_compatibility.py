"""Malformed graph input must not block usable records or rewrite reads."""

import json
from pathlib import Path

import pytest

from mempalace import hallways
from mempalace.config import MempalaceConfig


def _config(tmp_path):
    return MempalaceConfig(config_dir=tmp_path / "cfg", palace_path=tmp_path / "palace")


@pytest.mark.parametrize("envelope", [False, True])
def test_hallway_preimport_keeps_partial_dicts_but_skips_nonobjects(tmp_path, caplog, envelope):
    cfg = _config(tmp_path)
    path = Path(cfg.hallway_file)
    partial = {"wing": "alpha", "optional": "legacy"}
    records = [None, "private-marker", partial]
    path.write_text(json.dumps({"hallways": records} if envelope else records))
    before = path.read_bytes()
    assert hallways.list_hallways("alpha", config=cfg) == [partial]
    assert path.read_bytes() == before
    assert not Path(hallways._get_hallway_db(cfg)).exists()
    assert "private-marker" not in caplog.text
    assert "skipped 2 non-record entries" in caplog.text and str(path) in caplog.text
    assert len([r for r in caplog.records if r.name == "mempalace.hallways"]) == 1


@pytest.mark.parametrize("document", [{"hallways": "private-marker"}, {"hallways": {}}, 42])
def test_hallway_unsupported_document_stays_unchanged(tmp_path, caplog, document):
    cfg = _config(tmp_path)
    path = Path(cfg.hallway_file)
    path.write_text(json.dumps(document))
    before = path.read_bytes()
    assert hallways._load_hallways_json(cfg) == []
    assert path.read_bytes() == before
    assert "private-marker" not in caplog.text
    assert str(path) in caplog.text


@pytest.mark.parametrize(
    "content", [b'{"hallways": [\xff]}', b'\xef\xbb\xbf{"hallways": [{"wing": "alpha"}]}']
)
def test_hallway_encoding_read_is_safe(tmp_path, content):
    cfg = _config(tmp_path)
    path = Path(cfg.hallway_file)
    path.write_bytes(content)
    expected = [{"wing": "alpha"}] if content.startswith(b"\xef\xbb\xbf") else []
    assert hallways._load_hallways_json(cfg) == expected
    assert path.read_bytes() == content


@pytest.mark.parametrize("content", [b'{"hallways": [', b"[" * 2000 + b"0" + b"]" * 2000])
def test_decoder_failure_is_content_free_and_read_only(tmp_path, caplog, content):
    cfg = _config(tmp_path)
    path = Path(cfg.hallway_file)
    path.write_bytes(content)
    assert hallways.list_hallways(config=cfg) == []
    assert path.read_bytes() == content
    assert not Path(hallways._get_hallway_db(cfg)).exists()
    assert str(path) in caplog.text
    assert not any(r.exc_info for r in caplog.records)
