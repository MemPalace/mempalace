"""The installed Windows hub must not inherit Task Scheduler's low default priority."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows Task Scheduler cmdlets")
def test_hub_task_settings_use_normal_priority_without_registering_a_task():
    script = Path(__file__).resolve().parents[1] / "deploy/windows/install-hub-task.ps1"
    probe = r"""
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($env:MEM_TEST_SCRIPT_PATH, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw $parseErrors[0] }
$commands = $ast.FindAll({ param($n) $n -is [System.Management.Automation.Language.CommandAst] -and $n.GetCommandName() -eq 'New-ScheduledTaskSettingsSet' }, $true)
if ($commands.Count -ne 1) { throw "expected one task settings command" }
$settings = & ([scriptblock]::Create($commands[0].Extent.Text))
@{priority = $settings.Priority; multipleInstances = [string]$settings.MultipleInstances} | ConvertTo-Json -Compress
"""
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", probe],
        env={**os.environ, "MEM_TEST_SCRIPT_PATH": str(script)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=90,
        check=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    settings = json.loads(result.stdout)
    assert settings["priority"] == 4
    assert settings["multipleInstances"] == "IgnoreNew"
