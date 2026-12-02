# Starts QQSummarizer in the background and waits for /healthz.
#
# Checks Python, SQLite, Playwright Chromium, NapCat reachability, core
# configuration and the admin panel port before launching.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1

[CmdletBinding()]
param()

. "$PSScriptRoot\_common.ps1"

$root = Get-ProjectRoot
Set-Location -LiteralPath $root
$venvPython = Assert-VenvPython
$settings = Get-AppSettings

Write-Host "== QQSummarizer start =="

# ----------------------------------------------------------- already running?
$pidFile = Get-PidFilePath $settings
if (Test-Path -LiteralPath $pidFile) {
    $existing = [int]((Get-Content -LiteralPath $pidFile -Raw).Trim())
    $row = Get-ProcessSummary $existing
    if ($null -ne $row) {
        Write-Host "QQSummarizer is already running (PID $existing)."
        exit 0
    }
    Write-Warning "Removing stale PID file for process $existing."
    Remove-Item -LiteralPath $pidFile -Force
}

# ------------------------------------------------------------------ SQLite
$sqliteCheck = @'
import sqlite3
from app.core.config import Settings

settings = Settings()
settings.ensure_directories()
connection = sqlite3.connect(settings.database_path)
try:
    result = connection.execute("PRAGMA quick_check").fetchone()[0]
finally:
    connection.close()
print(result)
'@
$sqliteResult = Invoke-PythonScript -Code $sqliteCheck -Quiet
if (($sqliteResult | Out-String).Trim() -ne 'ok') {
    throw "SQLite check failed for the configured database. Run scripts\migrate.ps1 or restore a backup."
}
Write-Host "SQLite: ok"

# ------------------------------------------------------------------ environment
if ($settings.host -ne '127.0.0.1' -and $settings.host -ne 'localhost') {
    Write-Warning "Admin panel host is '$($settings.host)'. Keep it on 127.0.0.1 behind a VPN; do not expose it to the public internet."
}
if (-not $settings.microsoft_client_id_configured) {
    Write-Warning "QQS_MICROSOFT_CLIENT_ID is empty; Email delivery will stay disabled until Outlook is configured."
}
if (-not $settings.enable_scheduler) {
    Write-Warning "QQS_ENABLE_SCHEDULER=false: automatic summary/delivery loops are disabled."
}

# ------------------------------------------------------------------ NapCat
if ($settings.enable_napcat) {
    $napcatUri = [System.Uri]$settings.napcat_api_base
    $napcatPort = if ($napcatUri.Port -gt 0) { $napcatUri.Port } else { 80 }
    if (Test-TcpEndpoint -HostName $napcatUri.Host -Port $napcatPort) {
        Write-Host "NapCat: reachable at $($settings.napcat_api_base)"
    }
    else {
        Write-Warning "NapCat is not reachable at $($settings.napcat_api_base). Message collection will retry in the background."
    }
}
else {
    Write-Host "NapCat: disabled by configuration."
}

# ------------------------------------------------------------------ Chromium
$browserCheck = 'from playwright.sync_api import sync_playwright; p=sync_playwright().start(); b=p.chromium.launch(headless=True); b.close(); p.stop()'
& $venvPython -c $browserCheck *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Warning "Playwright Chromium check failed. Fix with: $venvPython -m playwright install chromium"
}
else {
    Write-Host "Chromium: ok"
}

# ------------------------------------------------------------------ port
$portInUse = Test-TcpEndpoint -HostName $settings.host -Port $settings.port
if ($portInUse) {
    throw "Port $($settings.port) on $($settings.host) is already in use by another process."
}

# ------------------------------------------------------------------ launch
$logDir = [System.IO.Path]::GetFullPath($settings.log_dir)
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stdoutLog = Join-Path $logDir 'console.out.log'
$stderrLog = Join-Path $logDir 'console.err.log'

Write-Host "Launching app on http://$($settings.host):$($settings.port) ..."
$process = Start-Process -FilePath $venvPython -ArgumentList @('-X', 'utf8', '-m', 'app') `
    -WorkingDirectory $root -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog -PassThru -WindowStyle Hidden
Set-Content -LiteralPath $pidFile -Value $process.Id -Encoding ascii

$healthUrl = "http://{0}:{1}/healthz" -f $settings.host, $settings.port
$ready = $false
for ($attempt = 1; $attempt -le 30; $attempt++) {
    Start-Sleep -Seconds 1
    if ($process.HasExited) {
        break
    }
    try {
        $response = Invoke-WebRequest -Uri $healthUrl -UseBasicParsing -TimeoutSec 2
        if ($response.StatusCode -eq 200) {
            $ready = $true
            break
        }
    }
    catch {
        # still starting
    }
}

if (-not $ready) {
    Write-Host "---- console.err.log (tail) ----"
    if (Test-Path -LiteralPath $stderrLog) {
        Get-Content -LiteralPath $stderrLog -Tail 40
    }
    Write-Host "---- console.out.log (tail) ----"
    if (Test-Path -LiteralPath $stdoutLog) {
        Get-Content -LiteralPath $stdoutLog -Tail 40
    }
    if (-not $process.HasExited) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
    throw "QQSummarizer did not become healthy at $healthUrl. See the logs above."
}

Write-Host "QQSummarizer started (PID $($process.Id))."
Write-Host "Admin panel: http://$($settings.host):$($settings.port)/"
Write-Host "Logs: $($settings.log_file) and $stdoutLog"
$bootstrapFile = Join-Path ([System.IO.Path]::GetFullPath($settings.data_dir)) 'bootstrap_admin_password.txt'
if (Test-Path -LiteralPath $bootstrapFile) {
    Write-Host "A generated admin password is stored in $bootstrapFile (delete it after the first login)."
}
else {
    Write-Host "Sign in with the bootstrap account configured in .env, or with an existing account."
}
