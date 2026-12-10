"""Importing mempalace turns ONNX Runtime's 1DS telemetry off before ONNX Runtime loads.

Checked in a fresh interpreter, since the variable only matters when ONNX
Runtime starts.
"""

import os
import subprocess
import sys

PROBE = (
    "import os, sys, mempalace; "
    "print(os.environ.get('ORT_DISABLE_TELEMETRY'), 'onnxruntime' in sys.modules)"
)


def _probe(env_value=None):
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    if env_value is not None:
        env["ORT_DISABLE_TELEMETRY"] = env_value
    out = subprocess.run(
        [sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, check=True
    )
    return out.stdout.split()


def test_import_disables_onnxruntime_telemetry_before_it_loads():
    value, loaded = _probe()
    assert value == "1"
    assert loaded == "False"  # set before anything imported onnxruntime


def test_an_exported_value_wins():
    value, _ = _probe("0")
    assert value == "0"
