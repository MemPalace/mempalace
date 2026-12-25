<#
  MemPalace hub runner for Windows: keeps `mempalace serve` running.

  Started at logon by the scheduled task that install-hub-task.ps1 registers
  (a copy of this file lives in ~/.mempalace/). Not meant to be run by hand;
  for a foreground hub just run `mempalace serve`.

  Task Scheduler only restarts a task that fails, and `serve` exits 0 on a
  clean stop, so the restart policy lives here instead: any exit is followed
  by another start.

  Exit status 2 is the writable-startup refusal: another process held the
  palace writer lease for the whole MEMPALACE_MCP_WRITER_WAIT_SECONDS wait.
  The systemd template stops on it because a server box has nothing else that
  should hold the lease. On a workstation the usual holder is an agent
  session's stdio MCP server that started before the hub did; it lets go when
  its session closes (or its idle watchdog fires, if MEMPALACE_MCP_IDLE_HOURS
  opts in), so the hub retries, more slowly, and logs each refusal.

  Compatible with Windows PowerShell 5.1 and PowerShell 7.
#>
param(
    [Parameter(Mandatory = $true)][string]$Mempalace,
    [string]$BindHost = '127.0.0.1',
    [int]$Port = 8765,
    [string]$LogPath = (Join-Path $env:USERPROFILE '.mempalace\hub.log'),
    [int]$RetrySeconds = 5,
    [int]$LeaseRetrySeconds = 60,
    [long]$MaxLogBytes = 10MB
)

$ErrorActionPreference = 'Continue'

# An always-on hub does not want the idle watchdog (8 h default for HTTP): it would
# only churn the process. Unbuffered UTF-8 output keeps the log current and
# readable, since Python's default encoding for a redirected stream is the ANSI
# code page.
$env:MEMPALACE_MCP_IDLE_HOURS = '0'
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONIOENCODING = 'utf-8'

$logDir = Split-Path -Parent $LogPath
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }

function Write-RunnerLog([string]$Message) {
    # AppendAllText writes UTF-8 without a BOM on both PowerShell editions,
    # matching what the redirected server output appends.
    [System.IO.File]::AppendAllText($LogPath, "=== $(Get-Date -Format s) $Message ===`r`n")
}

while ($true) {
    if ((Test-Path $LogPath) -and (Get-Item $LogPath).Length -gt $MaxLogBytes) {
        Move-Item $LogPath "$LogPath.1" -Force
    }
    Write-RunnerLog "starting: $Mempalace serve --host $BindHost --port $Port"
    # cmd does the redirection so the log gets the raw bytes; PowerShell 5.1
    # would re-encode them as UTF-16 and wrap stderr lines in error records.
    $cmdLine = "`"`"$Mempalace`" serve --host $BindHost --port $Port >> `"$LogPath`" 2>&1`""
    & "$env:SystemRoot\System32\cmd.exe" /d /c $cmdLine
    $code = $LASTEXITCODE
    if ($code -eq 2) {
        Write-RunnerLog "exit 2: palace writer lease held by another process; retrying in $LeaseRetrySeconds s"
        Start-Sleep -Seconds $LeaseRetrySeconds
    }
    else {
        Write-RunnerLog "exit $code; restarting in $RetrySeconds s"
        Start-Sleep -Seconds $RetrySeconds
    }
}
