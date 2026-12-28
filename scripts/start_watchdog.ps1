param(
    [int]$IntervalSeconds = 120,
    [switch]$Once
)

$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$watchdog = Join-Path $scriptDir 'quota_watchdog.py'

if ($Once) {
    & python -X utf8 $watchdog --once --verbose
    exit $LASTEXITCODE
}

Write-Host "[QuotaGuard] Starting standalone watchdog daemon (interval=${IntervalSeconds}s). Press Ctrl+C to stop."
& python -X utf8 $watchdog --daemon --interval $IntervalSeconds --verbose
