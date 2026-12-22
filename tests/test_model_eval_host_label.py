"""model_eval results are committed, so they must never record the real hostname."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

MODEL_EVAL = Path(__file__).resolve().parents[1] / "benchmarks" / "model_eval"

_spec = importlib.util.spec_from_file_location("model_eval_metrics", MODEL_EVAL / "metrics.py")
metrics = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = metrics  # dataclasses resolve annotations via sys.modules
_spec.loader.exec_module(metrics)


def test_gather_host_info_never_runs_hostname(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return None

    monkeypatch.setattr(metrics, "_run", fake_run)
    monkeypatch.setenv(metrics.HOST_LABEL_ENV, "rtx3090")
    info = metrics.gather_host_info()
    assert info.hostname == "rtx3090"
    assert all("hostname" not in cmd for cmd in calls)


@pytest.mark.parametrize("value", [None, "", "   "])
def test_host_label_defaults_to_local(monkeypatch, value) -> None:
    if value is None:
        monkeypatch.delenv(metrics.HOST_LABEL_ENV, raising=False)
    else:
        monkeypatch.setenv(metrics.HOST_LABEL_ENV, value)
    assert metrics.host_label() == "local"


def test_host_label_reads_env(monkeypatch) -> None:
    monkeypatch.setenv(metrics.HOST_LABEL_ENV, "  bench-a  ")
    assert metrics.host_label() == "bench-a"


def test_model_eval_sources_do_not_read_hostname() -> None:
    for path in MODEL_EVAL.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "gethostname" not in text, path.name
        assert "$(hostname)" not in text, path.name
        assert '["hostname"]' not in text, path.name
