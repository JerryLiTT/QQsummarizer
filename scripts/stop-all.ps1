# Stops QQSummarizer and NapCat (QQ / OneBot 11) in one step.
#
# The main app is stopped first so it stops writing to SQLite and closes its
# browser profiles, then NapCat is terminated. Both steps are idempotent.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\stop-all.ps1

[CmdletBinding()]
param()

$ErrorActionPreference = 'Continue'

Write-Host "== QQSummarizer one-click stop =="

$failures = @()

Write-Host "Stopping QQSummarizer ..."
try {
    & (Join-Path $PSScriptRoot 'stop.ps1')
}
catch {
    $failures += "QQSummarizer: $($_.Exception.Message)"
    Write-Warning "QQSummarizer did not stop cleanly: $($_.Exception.Message)"
}

Write-Host "Stopping NapCat ..."
try {
    & (Join-Path $PSScriptRoot 'stop-napcat.ps1')
}
catch {
    $failures += "NapCat: $($_.Exception.Message)"
    Write-Warning "NapCat did not stop cleanly: $($_.Exception.Message)"
}

Write-Host ""
Write-Host "== Result =="
$appListener = Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue
$napcatListener = Get-NetTCPConnection -LocalPort 3001 -State Listen -ErrorAction SilentlyContinue
if ($null -ne $appListener) {
    Write-Host "Admin panel is still listening on 127.0.0.1:8080."
}
else {
    Write-Host "Admin panel: stopped."
}
if ($null -ne $napcatListener) {
    Write-Host "OneBot 11 is still listening on 127.0.0.1:3001."
}
else {
    Write-Host "NapCat: stopped (OneBot port 3001 closed)."
}

if ($failures.Count -gt 0) {
    Write-Host ""
    Write-Host "Some services did not stop cleanly:"
    foreach ($failure in $failures) {
        Write-Host " - $failure"
    }
    exit 1
}

Write-Host "All services stopped."
