# Starts the portable NapCat runtime installed under napcat\.
#
# On the first run NapCat needs a QQ login. It rewrites
# napcat\napcat\cache\qrcode.png roughly every two minutes. This script opens
# an auto-refreshing local page (scripts\qr_viewer.py on 127.0.0.1:8099) so a
# scan never hits a stale snapshot. After a successful login the OneBot 11
# HTTP API and WebSocket server listen on 127.0.0.1:3001.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\start-napcat.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\start-napcat.ps1 -NoOpenQr

[CmdletBinding()]
param(
    [switch]$NoOpenQr,
    [int]$WaitSeconds = 60
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$napcatDir = Join-Path $root 'napcat'
$node = Join-Path $napcatDir 'node.exe'
$entry = Join-Path $napcatDir 'index.js'
$logDir = Join-Path $napcatDir 'logs'
$pidFile = Join-Path $logDir 'napcat.pid'
$outLog = Join-Path $logDir 'napcat.out.log'
$errLog = Join-Path $logDir 'napcat.err.log'
$qrFile = Join-Path $napcatDir 'napcat\cache\qrcode.png'
$venvPython = Join-Path $root '.venv\Scripts\python.exe'
$qrViewerScript = Join-Path $PSScriptRoot 'qr_viewer.py'
$viewerPidFile = Join-Path $logDir 'qr-viewer.pid'
$viewerOutLog = Join-Path $logDir 'qr-viewer.out.log'
$viewerErrLog = Join-Path $logDir 'qr-viewer.err.log'
$viewerUrl = 'http://127.0.0.1:8099/'

if (-not (Test-Path -LiteralPath $node) -or -not (Test-Path -LiteralPath $entry)) {
    throw "NapCat was not found under $napcatDir. Reinstall the portable package first."
}
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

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

function Start-QrViewer {
    if (-not (Test-Path -LiteralPath $venvPython) -or -not (Test-Path -LiteralPath $qrViewerScript)) {
        Write-Warning "The Python venv or scripts\qr_viewer.py is missing; using the static QR image."
        return $false
    }

    # Reuse a viewer that is already serving; starting a second one would fail
    # to bind 8099 and needlessly fall back to a stale static image.
    $listener = Get-NetTCPConnection -LocalPort 8099 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -ne $listener) {
        $ownerRow = Get-CimInstance Win32_Process -Filter "ProcessId = $($listener.OwningProcess)" -ErrorAction SilentlyContinue
        if (Test-QrViewerProcess $ownerRow) {
            Set-Content -LiteralPath $viewerPidFile -Value $ownerRow.ProcessId -Encoding ascii
            return $true
        }
        Write-Warning "Port 8099 is already in use by another process; using the static QR image."
        return $false
    }

    # Remove a stale/hung viewer that is not listening.
    if (Test-Path -LiteralPath $viewerPidFile) {
        $savedViewer = 0
        [void][int]::TryParse((Get-Content -LiteralPath $viewerPidFile -Raw).Trim(), [ref]$savedViewer)
        $row = Get-CimInstance Win32_Process -Filter "ProcessId = $savedViewer" -ErrorAction SilentlyContinue
        if (Test-QrViewerProcess $row) {
            Stop-Process -Id $savedViewer -Force -ErrorAction SilentlyContinue
        }
        Remove-Item -LiteralPath $viewerPidFile -Force -ErrorAction SilentlyContinue
    }
    $orphans = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { Test-QrViewerProcess $_ })
    foreach ($orphan in $orphans) {
        Stop-Process -Id $orphan.ProcessId -Force -ErrorAction SilentlyContinue
    }

    $viewerArgs = '"{0}" --port 8099' -f $qrViewerScript
    $viewer = Start-Process -FilePath $venvPython -ArgumentList $viewerArgs `
        -WorkingDirectory $root -RedirectStandardOutput $viewerOutLog `
        -RedirectStandardError $viewerErrLog -PassThru -WindowStyle Hidden
    Set-Content -LiteralPath $viewerPidFile -Value $viewer.Id -Encoding ascii
    $deadline = (Get-Date).AddSeconds(5)
    while ((Get-Date) -lt $deadline) {
        if ($viewer.HasExited) {
            break
        }
        $listener = Get-NetTCPConnection -LocalPort 8099 -State Listen -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($null -ne $listener) {
            return $true
        }
        Start-Sleep -Milliseconds 250
    }
    if ($viewer.HasExited) {
        $detail = ""
        if (Test-Path -LiteralPath $viewerErrLog) {
            $detail = (Get-Content -LiteralPath $viewerErrLog -Raw).Trim()
        }
        Write-Warning "QR viewer exited with code $($viewer.ExitCode). $detail"
    }
    else {
        Write-Warning "QR viewer did not start listening on 8099; stopping it."
        Stop-Process -Id $viewer.Id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $viewerPidFile -Force -ErrorAction SilentlyContinue
    return $false
}

function Open-QrViewer {
    if (Start-QrViewer) {
        # explorer.exe hands the URL to the already-running shell, so the
        # browser does not inherit this console's output handles and keep a
        # wrapper (e.g. a CI task) waiting after the script exits.
        Start-Process -FilePath 'explorer.exe' -ArgumentList $viewerUrl
        Write-Host "Opened the auto-refreshing QR page: $viewerUrl"
        return $true
    }
    return $false
}

# Open a copy, not the live file: some image viewers lock the original and
# then NapCat silently fails to refresh the QR when it expires. The QR is
# only 147x147, so it is also upscaled with nearest-neighbour sampling to stay
# scannable; and a stale QR is useless, so wait for the next refresh first.
Add-Type -AssemblyName System.Drawing

function Open-LoginQr {
    param(
        [string]$Source,
        [int]$MaxAgeSeconds = 90,
        [int]$WaitSeconds = 20
    )
    if (-not (Test-Path -LiteralPath $Source)) {
        return
    }
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        $age = ((Get-Date) - (Get-Item -LiteralPath $Source).LastWriteTime).TotalSeconds
        if ($age -le $MaxAgeSeconds) {
            break
        }
        Start-Sleep -Seconds 2
    }
    $age = ((Get-Date) - (Get-Item -LiteralPath $Source).LastWriteTime).TotalSeconds
    if ($age -gt $MaxAgeSeconds) {
        Write-Warning "The login QR has not refreshed for $([int]$age) seconds. Restart NapCat if it is stuck."
    }
    $copy = Join-Path $logDir 'login-qr.png'
    try {
        $image = [System.Drawing.Image]::FromFile((Resolve-Path -LiteralPath $Source).Path)
        try {
            $bitmap = New-Object System.Drawing.Bitmap -ArgumentList ($image.Width * 4), ($image.Height * 4)
            try {
                $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
                try {
                    $graphics.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::NearestNeighbor
                    $graphics.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::Half
                    $graphics.DrawImage($image, 0, 0, $bitmap.Width, $bitmap.Height)
                }
                finally {
                    $graphics.Dispose()
                }
                $bitmap.Save($copy, [System.Drawing.Imaging.ImageFormat]::Png)
            }
            finally {
                $bitmap.Dispose()
            }
        }
        finally {
            $image.Dispose()
        }
    }
    catch {
        try {
            Copy-Item -LiteralPath $Source -Destination $copy -Force
        }
        catch {
            Write-Warning "Could not copy the QR image: $($_.Exception.Message)"
            return
        }
    }
    Start-Process -FilePath 'explorer.exe' -ArgumentList $copy
    Write-Host "Opened the latest login QR snapshot: $copy"
}

if (Test-Path -LiteralPath $pidFile) {
    $saved = 0
    [void][int]::TryParse((Get-Content -LiteralPath $pidFile -Raw).Trim(), [ref]$saved)
    $owned = $false
    if ($saved -gt 0) {
        $row = Get-CimInstance Win32_Process -Filter "ProcessId = $saved" -ErrorAction SilentlyContinue
        if ($null -ne $row) {
            $command = [string]$row.CommandLine
            $owned = $command.IndexOf($napcatDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
        }
    }
    if (-not $owned) {
        Remove-Item -LiteralPath $pidFile -Force
    }
}

# The OneBot port stays closed until QQ login completes, so look for an
# already-running NapCat process instead of relying on the port here.
$existing = @(Get-CimInstance Win32_Process -Filter "Name = 'node.exe'" -ErrorAction SilentlyContinue |
    Where-Object {
        ([string]$_.CommandLine).IndexOf($napcatDir, [System.StringComparison]::OrdinalIgnoreCase) -ge 0
    })
if ($existing.Count -gt 0) {
    $ids = ($existing | ForEach-Object { $_.ProcessId }) -join ', '
    Write-Host "NapCat is already running (PID $ids)."
    $listener = Get-NetTCPConnection -LocalPort 3001 -State Listen -ErrorAction SilentlyContinue
    if ($null -eq $listener) {
        $viewerReady = $false
        if (-not $NoOpenQr) {
            $viewerReady = Open-QrViewer
            if (-not $viewerReady) {
                Open-LoginQr $qrFile
            }
        }
        if ($viewerReady) {
            Write-Host "QQ is not logged in. Scan the auto-refreshing QR page: $viewerUrl"
        }
        else {
            Write-Host "QQ is not logged in. Scan the latest QR image: $qrFile"
        }
    }
    elseif ($null -ne $listener) {
        Write-Host "OneBot 11 is listening on 127.0.0.1:3001."
    }
    exit 0
}

$listener = Get-NetTCPConnection -LocalPort 3001 -State Listen -ErrorAction SilentlyContinue
if ($null -ne $listener) {
    throw "Port 3001 is already in use. Stop the process that owns it before starting NapCat."
}

$started = Get-Date
$process = Start-Process -FilePath $node -ArgumentList 'index.js' -WorkingDirectory $napcatDir `
    -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru -WindowStyle Hidden
Set-Content -LiteralPath $pidFile -Value $process.Id -Encoding ascii
Write-Host "NapCat started (PID $($process.Id)). Logs: $logDir"

$viewerReady = $false
if (-not $NoOpenQr) {
    $viewerReady = Open-QrViewer
}

$deadline = (Get-Date).AddSeconds($WaitSeconds)
$listening = $false
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 500
    if ($process.HasExited) {
        throw "NapCat exited with code $($process.ExitCode). See $errLog and $outLog."
    }
    $listener = Get-NetTCPConnection -LocalPort 3001 -State Listen -ErrorAction SilentlyContinue
    if ($null -ne $listener) {
        $listening = $true
        break
    }
    if ((Test-Path -LiteralPath $qrFile) -and (Get-Item -LiteralPath $qrFile).LastWriteTime -ge $started) {
        if (-not $NoOpenQr -and -not $viewerReady) {
            Open-LoginQr $qrFile
        }
        if ($viewerReady) {
            Write-Host "QQ is not logged in. Scan the auto-refreshing QR page: $viewerUrl"
        }
        else {
            Write-Host "QQ is not logged in. Scan the QR image: $qrFile"
        }
        Write-Host "After scanning, re-run this script or check port 3001."
        exit 0
    }
}

if ($listening) {
    Write-Host "NapCat is logged in; OneBot 11 is listening on 127.0.0.1:3001."
}
elseif ($viewerReady) {
    Write-Host "NapCat is starting; the login QR will appear at $viewerUrl and refresh automatically."
}
else {
    Write-Host "NapCat is starting, but port 3001 is not listening yet. Check $outLog for the login QR code."
}
