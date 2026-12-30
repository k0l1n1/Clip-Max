# clip-watcher Studio PowerShell Launcher: .\web.ps1 [--port N] [--host H]
$candidates = @()
if ($env:VIRTUAL_ENV) {
    $candidates += (Join-Path $env:VIRTUAL_ENV "Scripts\python.exe")
}
$localVenvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (Test-Path $localVenvPy) { $candidates += $localVenvPy }
if ($env:LOCALAPPDATA) {
    $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe")
    $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Python\Python311\python.exe")
    $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Python\Python310\python.exe")
}
foreach ($cmdName in @("python3", "python")) {
    $cmd = Get-Command $cmdName -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*\WindowsApps\*") {
        $candidates += $cmd.Source
    }
}

$pythonBin = $null
$pythonArgs = @()
foreach ($cand in $candidates) {
    if ($cand -and (Test-Path $cand -ErrorAction SilentlyContinue)) {
        try {
            & $cand -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                $pythonBin = $cand
                break
            }
        } catch {}
    }
}

if (-not $pythonBin) {
    try {
        & py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $pythonBin = "py"
            $pythonArgs = @("-3")
        }
    } catch {}
}

if (-not $pythonBin) {
    Write-Error "Python 3.10+ was not found. Activate a virtual environment or install Python 3.10+."
    exit 1
}

if ($pythonBin -ne "py") {
    $pyDir = Split-Path -Parent $pythonBin
    $scriptsDir = Join-Path $pyDir "Scripts"
    if (Test-Path $scriptsDir) { $env:PATH = "$scriptsDir;$pyDir;$env:PATH" }
}

$env:PYTHONUNBUFFERED = "1"
$serverScript = Join-Path $PSScriptRoot "server.py"

Write-Host "Starting Clip Max Studio ..." -ForegroundColor Cyan
& $pythonBin @pythonArgs $serverScript @args
exit $LASTEXITCODE
