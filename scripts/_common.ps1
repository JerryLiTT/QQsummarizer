# Shared helpers for the QQSummarizer Windows scripts.
# Dot-source this file from the other scripts. Keep this file ASCII-only so
# Windows PowerShell 5.1 can parse it regardless of the system code page.

$ErrorActionPreference = 'Stop'

$script:ProjectRoot = Split-Path -Parent $PSScriptRoot
$script:VenvPython = Join-Path $script:ProjectRoot '.venv\Scripts\python.exe'
$script:AppSettings = $null

function Get-ProjectRoot {
    return $script:ProjectRoot
}

function Get-VenvPython {
    return $script:VenvPython
}

function Assert-VenvPython {
    if (-not (Test-Path -LiteralPath $script:VenvPython)) {
        throw "Virtual environment not found at $script:VenvPython. Run scripts\install.ps1 first."
    }
    return $script:VenvPython
}

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [string[]]$Arguments = @()
    )
    & $FilePath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code $LASTEXITCODE`: $FilePath $($Arguments -join ' ')"
    }
}

function Invoke-PythonScript {
    # Pipe the script through stdin ("python -") so multiline code and quotes
    # survive Windows PowerShell 5.1 native-argument quoting.
    param(
        [Parameter(Mandatory = $true)][string]$Code,
        [string[]]$Arguments = @(),
        [switch]$Quiet
    )
    $python = Assert-VenvPython
    $output = @($Code | & $python - @Arguments 2>&1)
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        foreach ($line in $output) { Write-Host $line }
        throw "Python script failed with exit code $exitCode."
    }
    if (-not $Quiet) {
        foreach ($line in $output) { Write-Host $line }
    }
    return $output
}

function Get-AppSettings {
    param([switch]$Refresh)
    if ($script:AppSettings -and -not $Refresh) {
        return $script:AppSettings
    }
    Assert-VenvPython | Out-Null
    $code = @'
import json
from app.core.config import Settings

s = Settings()
print(json.dumps({
    "host": s.host,
    "port": s.port,
    "data_dir": str(s.data_dir),
    "database_path": str(s.database_path),
    "log_dir": str(s.log_dir),
    "log_file": str(s.log_file),
    "napcat_api_base": s.napcat_api_base,
    "enable_napcat": s.enable_napcat,
    "enable_scheduler": s.enable_scheduler,
    "microsoft_client_id_configured": bool(s.microsoft_client_id),
    "browser_profiles_dir": str(s.browser_profiles_dir),
}))
'@
    $raw = Invoke-PythonScript -Code $code -Quiet
    $text = ($raw | Out-String).Trim()
    if (-not $text) {
        throw "Settings probe returned no output."
    }
    $script:AppSettings = $text | ConvertFrom-Json
    return $script:AppSettings
}

function Test-TcpEndpoint {
    param(
        [Parameter(Mandatory = $true)][string]$HostName,
        [Parameter(Mandatory = $true)][int]$Port,
        [int]$TimeoutMs = 1500
    )
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $task = $client.ConnectAsync($HostName, $Port)
        if (-not $task.Wait($TimeoutMs)) {
            return $false
        }
        return $client.Connected
    }
    catch {
        return $false
    }
    finally {
        $client.Dispose()
    }
}

function Get-PidFilePath {
    param($Settings)
    return [System.IO.Path]::GetFullPath((Join-Path $Settings.data_dir 'qqsummarizer.pid'))
}

function Get-ProcessSummary {
    param([int]$ProcessId)
    $row = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction SilentlyContinue
    if ($null -eq $row) {
        return $null
    }
    return $row
}
