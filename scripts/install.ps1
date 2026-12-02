# QQSummarizer installer for Windows PowerShell 5.1+.
#
# Creates .venv, installs pinned dependencies, installs the Playwright Chromium
# runtime, creates storage directories, writes .env from the example when it is
# missing, and applies database migrations.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -WithDevDependencies
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -SkipPlaywright
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -SkipDependencies

[CmdletBinding()]
param(
    [switch]$WithDevDependencies,
    [switch]$SkipPlaywright,
    [switch]$SkipDependencies
)

. "$PSScriptRoot\_common.ps1"

$root = Get-ProjectRoot
Set-Location -LiteralPath $root

Write-Host "== QQSummarizer install =="
Write-Host "Project root: $root"

# ---------------------------------------------------------------- Python check
$pythonCommand = 'python'
$pythonPrefix = @()
$launcher = Get-Command py -ErrorAction SilentlyContinue
if ($null -ne $launcher) {
    & py -3.11 -c "import sys" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $pythonCommand = 'py'
        $pythonPrefix = @('-3.11')
    }
}

try {
    $versionText = & $pythonCommand @pythonPrefix -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>&1
}
catch {
    throw "Python was not found. Install Python 3.11 or newer and enable 'Add python.exe to PATH'."
}
if ($LASTEXITCODE -ne 0) {
    throw "Python was not found. Install Python 3.11 or newer and enable 'Add python.exe to PATH'."
}
$pythonVersion = [version](($versionText | Out-String).Trim())
if ($pythonVersion -lt [version]'3.11.0') {
    throw "Python 3.11 or newer is required; found $pythonVersion."
}
Write-Host "Python: $pythonVersion"

# ------------------------------------------------------------------ Virtual env
$venvPython = Get-VenvPython
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Creating virtual environment at .venv ..."
    Invoke-Checked -FilePath $pythonCommand -Arguments ($pythonPrefix + @('-m', 'venv', (Join-Path $root '.venv')))
}
else {
    Write-Host "Reusing existing virtual environment."
}
$venvPython = Assert-VenvPython

# ---------------------------------------------------------------- Dependencies
if ($SkipDependencies) {
    Write-Warning "Skipped dependency installation. Use this only when the venv already contains the pinned packages."
}
else {
    Write-Host "Upgrading pip/wheel (best effort) ..."
    & $venvPython -m pip install --upgrade --disable-pip-version-check pip wheel
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Could not upgrade pip/wheel (offline?). Continuing with the installed versions."
    }
    Write-Host "Installing pinned runtime dependencies ..."
    Invoke-Checked -FilePath $venvPython -Arguments @('-m', 'pip', 'install', '-r', (Join-Path $root 'requirements.txt'))
    if ($WithDevDependencies) {
        Write-Host "Installing development/test dependencies ..."
        Invoke-Checked -FilePath $venvPython -Arguments @('-m', 'pip', 'install', '-r', (Join-Path $root 'requirements-dev.txt'))
    }
}

# ------------------------------------------------------------- Playwright
if (-not $SkipPlaywright) {
    Write-Host "Installing Playwright Chromium (required for DeepSeek/Doubao web automation) ..."
    Invoke-Checked -FilePath $venvPython -Arguments @('-m', 'playwright', 'install', 'chromium')
}
else {
    Write-Warning "Skipped Playwright Chromium. Automatic summaries will stay paused until it is installed."
}

# ---------------------------------------------------------------- .env + dirs
$envPath = Join-Path $root '.env'
if (-not (Test-Path -LiteralPath $envPath)) {
    Copy-Item -LiteralPath (Join-Path $root '.env.example') -Destination $envPath
    Write-Host "Created .env from .env.example."
    Write-Warning "Edit .env before the first start: set a bootstrap admin password and, if used, the Microsoft Client ID."
}
else {
    Write-Host ".env already exists; left unchanged."
}

$createDirs = @'
from app.core.config import Settings
Settings().ensure_directories()
print("storage directories ready")
'@
Invoke-PythonScript -Code $createDirs | Out-Null

# ------------------------------------------------------------------ Migrations
Write-Host "Applying database migrations ..."
Invoke-Checked -FilePath $venvPython -Arguments @('-m', 'alembic', '-c', (Join-Path $root 'alembic.ini'), 'upgrade', 'head')

# -------------------------------------------------------------- Dependency check
$checkCode = @'
import importlib.metadata as metadata

packages = (
    "fastapi",
    "uvicorn",
    "sqlalchemy",
    "alembic",
    "pydantic",
    "pydantic-settings",
    "httpx",
    "websockets",
    "jinja2",
    "python-multipart",
    "msal",
    "playwright",
)
for name in packages:
    try:
        print(f"  {name}=={metadata.version(name)}")
    except metadata.PackageNotFoundError:
        raise SystemExit(f"missing package: {name}")
'@
Write-Host "Dependency check:"
Invoke-PythonScript -Code $checkCode | Out-Null

Write-Host ""
Write-Host "Install completed."
Write-Host "Next steps:"
Write-Host "  1. Edit .env (bootstrap password, NapCat address, Microsoft Client ID)."
Write-Host "  2. powershell -ExecutionPolicy Bypass -File scripts\start.ps1"
Write-Host "  3. Open http://127.0.0.1:8080/ and sign in."
if ($WithDevDependencies) {
    Write-Host "  4. Run tests: .venv\Scripts\python.exe -m pytest"
}
