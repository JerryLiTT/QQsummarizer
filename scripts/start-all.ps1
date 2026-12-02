# Starts NapCat (QQ / OneBot 11) and QQSummarizer in one step.
#
# NapCat is started first (or reused if already running); the admin panel is
# then launched and checked via /healthz. If the QQ account is not logged in,
# an auto-refreshing QR page is opened so it can be scanned with mobile QQ.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\start-all.ps1 -NoOpenQr

[CmdletBinding()]
param(
    [switch]$NoOpenQr,
    [int]$NapcatWaitSeconds = 60
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$qrFile = Join-Path $root 'napcat\napcat\cache\qrcode.png'
$qrViewerUrl = 'http://127.0.0.1:8099/'

Write-Host "== QQSummarizer one-click start =="

# ------------------------------------------------------------------ NapCat
$napcatStarted = $true
try {
    $napcatArgs = @{ WaitSeconds = $NapcatWaitSeconds }
    if ($NoOpenQr) {
        $napcatArgs.NoOpenQr = $true
    }
    & (Join-Path $PSScriptRoot 'start-napcat.ps1') @napcatArgs
}
catch {
    $napcatStarted = $false
    Write-Warning "NapCat failed to start: $($_.Exception.Message)"
}

$napcatListening = $false
for ($attempt = 1; $attempt -le 20; $attempt++) {
    if (Get-NetTCPConnection -LocalPort 3001 -State Listen -ErrorAction SilentlyContinue) {
        $napcatListening = $true
        break
    }
    Start-Sleep -Milliseconds 500
}

# --------------------------------------------------------------- main app
& (Join-Path $PSScriptRoot 'start.ps1')

# ---------------------------------------------------------------- summary
Write-Host ""
Write-Host "== Result =="
Write-Host "Admin panel: http://127.0.0.1:8080/"
if (-not $napcatStarted) {
    Write-Host "NapCat: FAILED. See napcat\logs\napcat.err.log and napcat.out.log."
}
elseif ($napcatListening) {
    Write-Host "NapCat: logged in, OneBot 11 listening on 127.0.0.1:3001."
}
else {
    Write-Host "NapCat: process is running but QQ is not logged in yet."
    if ($NoOpenQr) {
        Write-Host "Scan the login QR: $qrFile"
    }
    else {
        Write-Host "Scan the auto-refreshing QR page: $qrViewerUrl"
        Write-Host "The page shows a warning if NapCat stops refreshing the QR."
    }
    Write-Host "After scanning, message collection resumes automatically."
}
