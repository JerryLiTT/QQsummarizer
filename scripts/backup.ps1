# Creates a consistent SQLite backup using the sqlite3 backup API.
#
# The backup contains messages, recalls, summaries, tasks, subscriptions,
# configuration and audit records. It does not contain the Microsoft token
# cache, the session key or .env; back those up separately if you need them.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\backup.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\backup.ps1 -OutputDirectory D:\backups

[CmdletBinding()]
param(
    [switch]$Quiet,
    [string]$OutputDirectory
)

. "$PSScriptRoot\_common.ps1"

$root = Get-ProjectRoot
Set-Location -LiteralPath $root
Assert-VenvPython | Out-Null
$settings = Get-AppSettings

$databasePath = [System.IO.Path]::GetFullPath($settings.database_path)
if (-not (Test-Path -LiteralPath $databasePath)) {
    throw "Database not found at $databasePath. Start the app once or run scripts\migrate.ps1."
}

if ($OutputDirectory) {
    $backupDir = [System.IO.Path]::GetFullPath($OutputDirectory)
}
else {
    $backupDir = Join-Path ([System.IO.Path]::GetFullPath($settings.data_dir)) 'backups'
}
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
$backupPath = Join-Path $backupDir "qqsummarizer-$stamp.sqlite3"

$backupCode = @'
import os
import sqlite3

source_path = os.environ["QQS_BACKUP_SOURCE"]
target_path = os.environ["QQS_BACKUP_TARGET"]
source = sqlite3.connect(source_path)
target = sqlite3.connect(target_path)
try:
    with target:
        source.backup(target)
    result = target.execute("PRAGMA integrity_check").fetchone()[0]
finally:
    target.close()
    source.close()
if result != "ok":
    os.remove(target_path)
    raise SystemExit(f"backup integrity check failed: {result}")
print(result)
'@

$env:QQS_BACKUP_SOURCE = $databasePath
$env:QQS_BACKUP_TARGET = $backupPath
try {
    $result = Invoke-PythonScript -Code $backupCode -Quiet
}
finally {
    Remove-Item Env:\QQS_BACKUP_SOURCE -ErrorAction SilentlyContinue
    Remove-Item Env:\QQS_BACKUP_TARGET -ErrorAction SilentlyContinue
}
if (($result | Out-String).Trim() -ne 'ok') {
    throw "Database backup integrity check failed."
}

$sizeMb = [math]::Round((Get-Item -LiteralPath $backupPath).Length / 1MB, 2)
if (-not $Quiet) {
    Write-Host "Backup written: $backupPath ($sizeMb MB)"
    Write-Host "Integrity check: ok"
}
else {
    Write-Host "Pre-migration backup: $backupPath"
}
