"""model_eval results are committed, so they must never record the real hostname."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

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
    info = metrics.gather_host_info("rtx3090")
    assert info.label == "rtx3090"
    assert not hasattr(info, "hostname")
    assert all("hostname" not in cmd for cmd in calls)


def test_gather_host_info_label_defaults_empty(monkeypatch) -> None:
    monkeypatch.setattr(metrics, "_run", lambda *a, **k: None)
    assert metrics.gather_host_info().label == ""


def test_model_eval_sources_do_not_read_hostname() -> None:
    for path in MODEL_EVAL.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "gethostname" not in text, path.name
        assert "$(hostname)" not in text, path.name
        assert '["hostname"]' not in text, path.name
