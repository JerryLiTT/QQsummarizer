# Applies database migrations after taking a backup.
#
# History is preserved: migrations never drop summaries, tasks or message
# history. If an upgrade fails, stop the app and restore the newest file in
# <data>\backups over the database, then delete the -wal/-shm companions and
# retry. The app also applies migrations automatically on every start.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\migrate.ps1

[CmdletBinding()]
param()

. "$PSScriptRoot\_common.ps1"

$root = Get-ProjectRoot
Set-Location -LiteralPath $root
$venvPython = Assert-VenvPython
$settings = Get-AppSettings

Write-Host "== QQSummarizer migrate =="

$createDirs = @'
from app.core.config import Settings
Settings().ensure_directories()
print("storage directories ready")
'@
Invoke-PythonScript -Code $createDirs | Out-Null

$databasePath = [System.IO.Path]::GetFullPath($settings.database_path)
if (Test-Path -LiteralPath $databasePath) {
    Write-Host "Backing up the existing database before migrating ..."
    & (Join-Path $PSScriptRoot 'backup.ps1') -Quiet
    if ($LASTEXITCODE -ne 0) {
        throw "Backup failed; migration aborted before changing the database."
    }
}
else {
    Write-Host "No existing database at $databasePath; migrations will create it."
}

Write-Host "Upgrading to head ..."
& $venvPython -m alembic -c (Join-Path $root 'alembic.ini') upgrade head
if ($LASTEXITCODE -ne 0) {
    $backupDir = Join-Path ([System.IO.Path]::GetFullPath($settings.data_dir)) 'backups'
    Write-Host ""
    Write-Warning "Migration failed. To recover:"
    Write-Host "  1. powershell -ExecutionPolicy Bypass -File scripts\stop.ps1"
    Write-Host "  2. Copy the newest .sqlite3 file from $backupDir over $databasePath"
    Write-Host "  3. Delete $databasePath-wal and $databasePath-shm if present"
    Write-Host "  4. Run scripts\migrate.ps1 again after fixing the cause"
    throw "Database migration failed."
}

Write-Host "Current revision:"
& $venvPython -m alembic -c (Join-Path $root 'alembic.ini') current
Write-Host "Migration completed. Existing summaries and tasks were preserved."
