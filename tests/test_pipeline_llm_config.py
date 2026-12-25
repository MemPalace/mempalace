"""The pipeline's local LLM settings come from flags or the environment only."""

from __future__ import annotations

import pytest

from tools.pipeline.core import ninfer_client
from tools.pipeline.core.logstream_bus import LogstreamBus
from tools.pipeline.core.ninfer_client import EmbeddingClient, NInferClient

_ENV_VARS = (
    ninfer_client.LLM_URL_ENV,
    ninfer_client.EMBED_URL_ENV,
    ninfer_client.CHAT_MODEL_ENV,
    ninfer_client.RERANK_MODEL_ENV,
    ninfer_client.SYSTEMONE_MODEL_ENV,
    ninfer_client.EMBED_MODEL_ENV,
    "MEMPALACE_PIPELINE_AGENT_ID",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_unconfigured_clients_skip_the_server_without_a_request(monkeypatch):
    def no_network(self, path, payload=None, timeout=None):
        raise AssertionError(f"unexpected request to {path}")

    monkeypatch.setattr(NInferClient, "_request_json", no_network)
    monkeypatch.setattr(EmbeddingClient, "_request_json", no_network)

    llm = NInferClient().probe()
    embed = EmbeddingClient().probe()

    assert not llm.ok and ninfer_client.LLM_URL_ENV in llm.error
    assert not embed.ok and ninfer_client.EMBED_URL_ENV in embed.error


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv(ninfer_client.LLM_URL_ENV, "http://llm.invalid/v1/")
    monkeypatch.setenv(ninfer_client.EMBED_URL_ENV, "http://embed.invalid/v1")
    monkeypatch.setenv(ninfer_client.CHAT_MODEL_ENV, "chat-model")
    monkeypatch.setenv(ninfer_client.RERANK_MODEL_ENV, "rerank-model")
    monkeypatch.setenv(ninfer_client.SYSTEMONE_MODEL_ENV, "judge-model")
    monkeypatch.setenv(ninfer_client.EMBED_MODEL_ENV, "embed-model")

    llm = NInferClient()
    embed = EmbeddingClient()

    assert llm.base_url == "http://llm.invalid/v1"
    assert (llm.chat_model, llm.rerank_model, llm.systemone_model) == (
        "chat-model",
        "rerank-model",
        "judge-model",
    )
    assert (embed.base_url, embed.model) == ("http://embed.invalid/v1", "embed-model")


def test_explicit_arguments_win_over_the_environment(monkeypatch):
    monkeypatch.setenv(ninfer_client.LLM_URL_ENV, "http://env.invalid/v1")

    assert NInferClient(base_url="http://flag.invalid/v1").base_url == "http://flag.invalid/v1"


def test_probe_picks_the_first_listed_chat_model_and_skips_unset_layers(monkeypatch):
    calls = []

    def fake_request(self, path, payload=None, timeout=None):
        calls.append(path)
        if path == "/models":
            return {"data": [{"id": "served-model"}]}
        raise AssertionError(f"unexpected request to {path}")

    monkeypatch.setattr(NInferClient, "_request_json", fake_request)

    probe = NInferClient(base_url="http://llm.invalid/v1").probe()

    assert probe.ok and probe.supports_chat
    assert not probe.supports_rerank and not probe.supports_systemone
    assert calls == ["/models"]


def test_logstream_identity_is_neutral_unless_configured(monkeypatch):
    assert LogstreamBus().agent_id == "pipeline:mempalace"

    monkeypatch.setenv("MEMPALACE_PIPELINE_AGENT_ID", "host:harness:project")
    assert LogstreamBus().agent_id == "host:harness:project"
    assert LogstreamBus(agent_id="explicit").agent_id == "explicit"


def test_build_train_refuses_a_report_from_before_the_review_rename(tmp_path):
    """An old report lacks ``review_required``; loading it must not drop the flag."""
    import json

    from tools.pipeline.cli import _load_wave_from_report

    report = tmp_path / "backlog_wave_report.json"
    report.write_text(
        json.dumps({"waves": [{"wave_id": "t1-core-01", "subsystem": "core", "items": []}]}),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="re-run backlog-report or plan-waves"):
        _load_wave_from_report(report, "t1-core-01")
