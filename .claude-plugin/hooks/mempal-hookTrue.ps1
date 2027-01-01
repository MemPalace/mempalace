# Runs a Claude Code hook under PowerShell, the shell Claude Code uses on Windows
# when it does not find Git Bash. `bash` is then missing or is the WSL launcher,
# and neither can run the .sh wrappers in this folder.
#
# hooks.json reaches this file with `. ".../mempal-hook$true"`: $true is "True"
# here and empty in sh and bash, which read the comment-only file mempal-hook and
# go on to `exec bash <wrapper>.sh`. PowerShell gets to that `exec` too, so this
# script defines it: there it ends the process with the hook's exit code.
param([string]$Hook)

$mempalHookExit = 1
function exec { exit $mempalHookExit }

# Same guard as mempal_hook_run.sh: never import mempalace from the project
# directory the hook runs in.
$env:PYTHONSAFEPATH = '1'

# Nothing here needs a module. Without this line PowerShell searches every
# installed module before it reports a missing command, which takes seconds.
$PSModuleAutoLoadingPreference = 'None'

$mempalace = @(Get-Command mempalace -CommandType Application -ErrorAction SilentlyContinue)[0]
if (-not $mempalace) {
    [Console]::Error.WriteLine('MemPalace hook error: could not find the mempalace command on PATH')
    return
}

if ($Hook -ne 'session-end') {
    & $mempalace.Source hook run --hook $Hook --harness claude-code
    $mempalHookExit = $LASTEXITCODE
    return
}

# Claude Code cancels a plugin's SessionEnd hook after 1.5s and a mempalace start
# can take longer, so hand the save to a detached process and return. The shell
# launch keeps Claude Code's output pipes out of that process; stdin goes through
# a file, copied as bytes so that no encoding touches it.
$ErrorActionPreference = 'Stop'
$env:MEMPAL_HOOK_COMMAND = $mempalace.Source
$env:MEMPAL_HOOK_PAYLOAD = [IO.Path]::GetTempFileName()
$file = [IO.File]::Create($env:MEMPAL_HOOK_PAYLOAD)
[Console]::OpenStandardInput().CopyTo($file)
$file.Dispose()
$start = [Diagnostics.ProcessStartInfo]::new($env:ComSpec)
$start.Arguments = '/d /s /c ""%MEMPAL_HOOK_COMMAND%" hook run --hook session-end --harness claude-code < "%MEMPAL_HOOK_PAYLOAD%" & del "%MEMPAL_HOOK_PAYLOAD%""'
$start.UseShellExecute = $true
$start.WindowStyle = 'Hidden'
[void][Diagnostics.Process]::Start($start)
[Console]::Out.Write('{}')
$mempalHookExit = 0
