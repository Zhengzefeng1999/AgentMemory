# AgentMemory daemon state probe for start-daemon.bat
# Pure ASCII on purpose: Windows PowerShell 5.1 reads BOM-less files as GBK.
#
# Output (stdout, single token):
#   DOWN   - nothing listening on the port, daemon must be started
#   STALE  - daemon is listening but scripts/ is newer than the running process
#   FRESH  - daemon is listening and already running the current code
#
# With -WriteStamp: record current scripts/ mtime into daemon.start-stamp so the
# next probe has a baseline, then print the ticks. Used right after a restart.
#
# Two independent baselines are used (whichever is later wins):
#   1. daemon.start-stamp  - mtime captured when the launcher last started daemon
#   2. process StartTime   - survives a missing/corrupt stamp file
# If either says "scripts changed since that moment", we restart.

param(
    [int]$Port = 8123,
    # default to the repository this script lives in, so the packaged copy works
    # without editing a hard-coded path
    [string]$Root = (Split-Path -Parent $PSScriptRoot),
    [switch]$WriteStamp
)

$ErrorActionPreference = 'SilentlyContinue'

$stampFile = Join-Path $Root 'daemon.start-stamp'
$scriptsDir = Join-Path $Root 'scripts'

function Get-ScriptsTicks {
    $py = Get-ChildItem -Path $scriptsDir -Filter '*.py' -ErrorAction SilentlyContinue
    if (-not $py) { return 0 }
    $max = ($py | Measure-Object -Property LastWriteTime -Maximum).Maximum
    if (-not $max) { return 0 }
    return $max.Ticks
}

$nowTicks = Get-ScriptsTicks

if ($WriteStamp) {
    try {
        Set-Content -Path $stampFile -Value $nowTicks -Encoding ASCII -ErrorAction Stop
    } catch {
        # a failed stamp write must never block the launcher
    }
    Write-Output $nowTicks
    exit 0
}

function Get-ListenPid {
    # NOTE: do not name this parameter $P. Calls use -Port; PowerShell silently
    # binds a mismatched single-letter param to 0 instead of erroring, which made
    # the needle ':' + 0 and picked up an unrelated listener (observed 2026-12-15).
    param([int]$Port)
    $needle = ':' + $Port
    $lines = netstat -ano | Select-String -SimpleMatch $needle | Select-String -SimpleMatch 'LISTENING'
    foreach ($l in $lines) {
        $parts = ($l.ToString().Trim() -split '\s+')
        if ($parts.Length -ge 5) {
            $candidate = 0
            if ([int]::TryParse($parts[-1], [ref]$candidate) -and $candidate -gt 0) {
                return $candidate
            }
        }
    }
    return 0
}

$listenPid = Get-ListenPid -Port $Port
if ($listenPid -eq 0) {
    Write-Output 'DOWN'
    exit 0
}

# baseline A: stamp written by this launcher on the previous successful start
$stampTicks = 0
if (Test-Path $stampFile) {
    $raw = (Get-Content -Path $stampFile -Raw -ErrorAction SilentlyContinue)
    if ($raw) {
        $raw = $raw.Trim()
        if ($raw -match '^\d+$') {
            [long]$parsed = 0
            if ([long]::TryParse($raw, [ref]$parsed)) { $stampTicks = $parsed }
        }
    }
}

# baseline B: actual process start time (independent of the stamp file)
$procTicks = 0
$proc = Get-Process -Id $listenPid -ErrorAction SilentlyContinue
if ($proc) {
    try {
        $st = $proc.StartTime
        if ($st) { $procTicks = $st.Ticks }
    } catch {
        # StartTime can throw on some access configurations; stamp alone still works
    }
}

# plain comparison, not [Math]::Max: PS 5.1 eagerly binds Max(int,int) and then
# fails to convert the 18-digit Ticks value into Int32.
[long]$baseline = $stampTicks
if ($procTicks -gt $baseline) { $baseline = $procTicks }

if ($nowTicks -gt $baseline) {
    Write-Output 'STALE'
} else {
    Write-Output 'FRESH'
}
exit 0
