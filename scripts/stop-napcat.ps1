# Stops the portable NapCat runtime started by scripts\start-napcat.ps1 and
# the local QR viewer (scripts\qr_viewer.py).
#
# Only node.exe processes whose command line contains this project's napcat
# directory and Python processes running this project's qr_viewer.py are
# terminated. The desktop QQ client and other Node/Python processes are left
# untouched.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\stop-napcat.ps1

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$napcatDir = Join-Path $root 'napcat'
$logDir = Join-Path $napcatDir 'logs'
$pidFile = Join-Path $logDir 'napcat.pid'
$viewerPidFile = Join-Path $logDir 'qr-viewer.pid'

function Test-OwnProcess {
    param($Row)
    if ($null -eq $Row) {
        return $false
    }
    if ($Row.Name -ne 'node.exe') {
        return $false
    }
    $command = [string]$Row.CommandLine
    return $command.IndexOf($napcatDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
}

function Test-QrViewerProcess {
    param($Row)
    if ($null -eq $Row) {
        return $false
    }
    $command = [string]$Row.CommandLine
    if (-not $command) {
        return $false
    }
    return ($command.IndexOf($root, [System.StringComparison]::OrdinalIgnoreCase) -ge 0) -and
        ($command.IndexOf('qr_viewer.py', [System.StringComparison]::OrdinalIgnoreCase) -ge 0)
}

$viewerTargets = @()
if (Test-Path -LiteralPath $viewerPidFile) {
    $savedViewer = 0
    [void][int]::TryParse((Get-Content -LiteralPath $viewerPidFile -Raw).Trim(), [ref]$savedViewer)
    $row = Get-CimInstance Win32_Process -Filter "ProcessId = $savedViewer" -ErrorAction SilentlyContinue
    if (Test-QrViewerProcess $row) {
        $viewerTargets += $savedViewer
    }
}
# Also catch a viewer started without a PID file, or with a stale one.
$viewerRows = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue
foreach ($row in $viewerRows) {
    if (Test-QrViewerProcess $row) {
        $viewerTargets += [int]$row.ProcessId
    }
}
foreach ($target in ($viewerTargets | Sort-Object -Unique)) {
    if (-not (Get-Process -Id $target -ErrorAction SilentlyContinue)) {
        continue
    }
    Write-Host "Stopping QR viewer (PID $target) ..."
    try {
        & taskkill.exe /PID $target /T /F 2>$null | Out-Null
    }
    catch {
    }
    $deadline = (Get-Date).AddSeconds(10)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $target -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 200
    }
    if (Get-Process -Id $target -ErrorAction SilentlyContinue) {
        Write-Warning "QR viewer PID $target did not stop; close it from Task Manager."
    }
}
if (Test-Path -LiteralPath $viewerPidFile) {
    Remove-Item -LiteralPath $viewerPidFile -Force
}

$targets = @()

if (Test-Path -LiteralPath $pidFile) {
    $saved = 0
    [void][int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$saved)
    if ($saved -gt 0) {
        $row = Get-CimInstance Win32_Process -Filter "ProcessId = $saved" -ErrorAction SilentlyContinue
        if (Test-OwnProcess $row) {
            $targets += $saved
        }
        elseif ($null -ne $row) {
            throw "PID $saved is running but does not look like NapCat for $root. Refusing to stop it."
        }
    }
}

# Also catch orphaned instances from a crashed or double start.
$rows = Get-CimInstance Win32_Process -Filter "Name = 'node.exe'" -ErrorAction SilentlyContinue
foreach ($row in $rows) {
    if (Test-OwnProcess $row) {
        $targets += [int]$row.ProcessId
    }
}

if ($targets.Count -eq 0) {
    Write-Host "NapCat is not running."
    if (Test-Path -LiteralPath $pidFile) {
        Remove-Item -LiteralPath $pidFile -Force
    }
    exit 0
}

foreach ($target in ($targets | Sort-Object -Unique)) {
    if (-not (Get-Process -Id $target -ErrorAction SilentlyContinue)) {
        continue
    }
    Write-Host "Stopping NapCat (PID $target) ..."
    try {
        & taskkill.exe /PID $target /T /F 2>$null | Out-Null
    }
    catch {
        # Killing the parent with /T may already have taken the child down.
    }
    $deadline = (Get-Date).AddSeconds(30)
    while ((Get-Date) -lt $deadline) {
        if (-not (Get-Process -Id $target -ErrorAction SilentlyContinue)) {
            break
        }
        Start-Sleep -Milliseconds 200
    }
    if (Get-Process -Id $target -ErrorAction SilentlyContinue) {
        throw "Process $target is still running. Stop it from Task Manager, then re-run this script."
    }
}

if (Test-Path -LiteralPath $pidFile) {
    Remove-Item -LiteralPath $pidFile -Force
}
Write-Host "NapCat stopped."
exit 0
