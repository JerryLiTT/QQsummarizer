# Stops the QQSummarizer process started by scripts\start.ps1.
#
# The script only terminates a process it can prove belongs to this project:
# the PID from storage\qqsummarizer.pid whose command line contains this
# project path and "-m app". On Windows a console process cannot be asked to
# shut down gracefully, so the process is terminated; SQLite WAL keeps the
# database consistent and open tasks are recovered on the next start.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\stop.ps1

[CmdletBinding()]
param()

. "$PSScriptRoot\_common.ps1"

$root = Get-ProjectRoot
Set-Location -LiteralPath $root
Assert-VenvPython | Out-Null
$settings = Get-AppSettings
$pidFile = Get-PidFilePath $settings

function Test-OwnProcess {
    param($Row)
    if ($null -eq $Row) {
        return $false
    }
    $command = [string]$Row.CommandLine
    if (-not $command) {
        return $false
    }
    return ($command.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and
        ($command -match '(^|\s)-m\s+app(\s|$)')
}

$targets = @()

if (Test-Path -LiteralPath $pidFile) {
    $savedPid = [int]((Get-Content -LiteralPath $pidFile -Raw).Trim())
    $row = Get-ProcessSummary $savedPid
    if (Test-OwnProcess $row) {
        $targets += $savedPid
    }
    elseif ($null -ne $row) {
        throw "PID $savedPid is running but does not look like QQSummarizer for $root. Refusing to stop it."
    }
    else {
        Write-Host "PID file was stale; no process $savedPid is running."
    }
}

if ($targets.Count -eq 0) {
    # Fallback: find an orphaned "python -m app" started from this project.
    $rows = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue
    foreach ($row in $rows) {
        if (Test-OwnProcess $row) {
            $targets += [int]$row.ProcessId
        }
    }
}

if ($targets.Count -eq 0) {
    Write-Host "QQSummarizer is not running."
    if (Test-Path -LiteralPath $pidFile) {
        Remove-Item -LiteralPath $pidFile -Force
    }
    exit 0
}

foreach ($appPid in $targets) {
    Write-Host "Stopping QQSummarizer (PID $appPid) ..."
    # The venv python.exe can be a launcher whose child runs the actual app,
    # so terminate the whole tree instead of only the recorded PID.
    & taskkill.exe /PID $appPid /T /F 2>$null | Out-Null
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $appPid -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 200
    }
    if (Get-Process -Id $appPid -ErrorAction SilentlyContinue) {
        throw "Process $appPid is still running. Stop it from Task Manager, then re-run this script."
    }
}

if (Test-Path -LiteralPath $pidFile) {
    Remove-Item -LiteralPath $pidFile -Force
}
Write-Host "QQSummarizer stopped."
