<#
.SYNOPSIS
  Run the MemPalace hub (`mempalace serve`) at logon on Windows.

.DESCRIPTION
  Registers a per-user scheduled task that starts at logon, runs with no
  console window, and keeps `mempalace serve` running through
  mempalace-hub-runner.ps1 (restarts on any exit, logs to ~/.mempalace/hub.log).

  With a hub running, every `mempalace-mcp` stdio server that an agent session
  starts forwards its requests to the hub instead of opening the palace itself,
  so one process owns ChromaDB however many sessions are open. No client
  configuration changes are needed.

  Install (from a checkout, or a downloaded copy of deploy/windows/):
    powershell -ExecutionPolicy Bypass -File deploy\windows\install-hub-task.ps1

  Uninstall:
    powershell -ExecutionPolicy Bypass -File deploy\windows\install-hub-task.ps1 -Uninstall

  The task runs as you, only while you are logged on, with standard rights; no
  administrator prompt is needed.

  The palace allows one writer. If agent sessions are already running with
  their own stdio servers, the hub waits for their lease and keeps retrying
  (see the runner); close those sessions, or stop their `mempalace-mcp`
  processes, to let it start at once.

.PARAMETER Mempalace
  Absolute path to mempalace.exe. Defaults to the one on PATH. The task does
  not see changes to PATH made later, so reinstall if mempalace moves.

.PARAMETER BindHost
  Address to bind. Every bind requires a bearer token: `serve` reuses or creates
  the palace's stored one, which local clients read. A non-loopback bind also
  mines only under allowed roots; see website/guide/remote-server.md.
#>
[CmdletBinding()]
param(
    [switch]$Uninstall,
    [string]$Mempalace,
    [string]$BindHost = '127.0.0.1',
    [int]$Port = 8765,
    [string]$TaskName = 'MemPalace Hub',
    [switch]$NoStart
)

$ErrorActionPreference = 'Stop'

$stateDir = Join-Path $env:USERPROFILE '.mempalace'
$runnerPath = Join-Path $stateDir 'hub-runner.ps1'
$logPath = Join-Path $stateDir 'hub.log'

function Stop-HubProcess {
    # Stopping the task ends the runner, but not necessarily the server it
    # started, so end the runner's whole process tree.
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    $all = @(Get-CimInstance Win32_Process)
    $escaped = [regex]::Escape($runnerPath)
    $pending = [System.Collections.Generic.Queue[uint32]]::new()
    $all | Where-Object { $_.CommandLine -match $escaped } | ForEach-Object { $pending.Enqueue($_.ProcessId) }
    $tree = @()
    while ($pending.Count -gt 0) {
        $id = $pending.Dequeue()
        $tree += $id
        $all | Where-Object { $_.ParentProcessId -eq $id -and $tree -notcontains $_.ProcessId } |
            ForEach-Object { $pending.Enqueue($_.ProcessId) }
    }
    # Parents first, so a runner cannot start a new server mid-kill. A process
    # that already exited is fine.
    foreach ($id in $tree) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
}

if ($Uninstall) {
    Stop-HubProcess
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    }
    else {
        Write-Host "No scheduled task named '$TaskName'."
    }
    if (Test-Path $runnerPath) { Remove-Item $runnerPath -Force }
    Write-Host "The log ($logPath) is left in place."
    return
}

if (-not $Mempalace) {
    $cmd = Get-Command mempalace -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $cmd) {
        throw "mempalace is not on PATH. Install it (uv tool install mempalace) or pass -Mempalace <path to mempalace.exe>."
    }
    $Mempalace = $cmd.Source
}
$Mempalace = (Resolve-Path $Mempalace).Path

# Stop a previous install first, so its server frees the port and the lease.
Stop-HubProcess

if (-not (Test-Path $stateDir)) { New-Item -ItemType Directory -Path $stateDir -Force | Out-Null }
# The task runs a copy outside the checkout, so moving or deleting the
# checkout does not break logon.
Copy-Item (Join-Path $PSScriptRoot 'mempalace-hub-runner.ps1') $runnerPath -Force

# conhost --headless gives the console-subsystem processes a console with no
# window. Launching powershell.exe directly from the task would flash one at
# every logon, and -WindowStyle Hidden still shows it briefly.
$powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$runnerArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$runnerPath`" " +
    "-Mempalace `"$Mempalace`" -BindHost $BindHost -Port $Port -LogPath `"$logPath`""
$action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32\conhost.exe') `
    -Argument "--headless `"$powershell`" $runnerArgs" -WorkingDirectory $env:USERPROFILE

$user = "$env:USERDOMAIN\$env:USERNAME"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -Priority 4
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description "MemPalace hub: mempalace serve on ${BindHost}:$Port (log: $logPath)" `
    -Force | Out-Null
Write-Host "Registered scheduled task '$TaskName' (runs at logon)."
Write-Host "  mempalace: $Mempalace"
Write-Host "  bind     : ${BindHost}:$Port"
Write-Host "  log      : $logPath"

if ($NoStart) { return }

Start-ScheduledTask -TaskName $TaskName
$probeHost = if ($BindHost -in @('0.0.0.0', '::')) { '127.0.0.1' } else { $BindHost }
$url = "http://${probeHost}:$Port/healthz"
$deadline = (Get-Date).AddSeconds(60)
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    try {
        Invoke-WebRequest $url -UseBasicParsing -TimeoutSec 2 | Out-Null
        Write-Host "Hub is up: $url"
        return
    }
    catch { }
}
Write-Warning "The hub did not answer $url within 60 s. It may be waiting for the palace writer lease held by an open agent session; see $logPath."
