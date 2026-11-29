param([switch]$CheckOnly)

$ErrorActionPreference = "Stop"

function Refresh-ProcessPath {
    $machine = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [Environment]::GetEnvironmentVariable("Path", "User")
    $parts = @($machine, $user, $env:Path) | Where-Object { $_ }
    $seen = @{}
    $merged = foreach ($part in $parts) {
        foreach ($entry in $part.Split(";")) {
            $entry = $entry.Trim().Trim('"')
            if ($entry -and -not $seen.ContainsKey($entry.ToLowerInvariant())) {
                $seen[$entry.ToLowerInvariant()] = $true
                $entry
            }
        }
    }
    $env:Path = ($merged -join ";")
    $nodeDir = Join-Path ${env:ProgramFiles} "nodejs"
    if (Test-Path $nodeDir) { $env:Path = "$nodeDir;$env:Path" }
    $local = $env:LOCALAPPDATA
    if ($local) {
        Get-ChildItem (Join-Path $local "Programs\Python") -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | ForEach-Object {
                $env:Path = "$($_.FullName);$($_.FullName)\Scripts;$env:Path"
            }
    }
}

function Test-PythonRuntime {
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) {
        & $py.Source -3.12 -c "import sys; raise SystemExit(0 if sys.version_info[:2] >= (3,12) else 1)" 2>$null
        if ($LASTEXITCODE -eq 0) { return $true }
    }
    foreach ($name in @("python.exe", "python3.exe")) {
        $command = Get-Command $name -ErrorAction SilentlyContinue
        if ($command) {
            & $command.Source -c "import sys; raise SystemExit(0 if sys.version_info[:2] >= (3,12) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) { return $true }
        }
    }
    return $false
}

function Test-NodeRuntime {
    $node = Get-Command node.exe -ErrorAction SilentlyContinue
    if (-not $node) { return $false }
    $version = (& $node.Source --version 2>$null | Out-String).Trim()
    if ($version -notmatch '^v(\d+)\.') { return $false }
    if ([int]$Matches[1] -lt 20) { return $false }
    return [bool](Get-Command npm.cmd -ErrorAction SilentlyContinue)
}

function Install-WingetPackage([string]$Id, [string]$Label, [string]$DownloadUrl) {
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $winget) {
        Write-Host "$Label is missing and winget is not available."
        Write-Host "Install Microsoft App Installer, or download from $DownloadUrl"
        Start-Process $DownloadUrl
        throw "winget is required for automatic $Label installation."
    }
    Write-Host "Installing $Label with winget ($Id)..."
    & $winget.Source install --id $Id --exact --source winget --silent `
        --accept-package-agreements --accept-source-agreements --no-upgrade `
        --disable-interactivity
    if ($LASTEXITCODE -ne 0) {
        throw "$Label installation failed with exit code $LASTEXITCODE."
    }
    Refresh-ProcessPath
}

Refresh-ProcessPath
$pythonOk = Test-PythonRuntime
$nodeOk = Test-NodeRuntime

if ($CheckOnly) {
    Write-Host "Python: $pythonOk"
    Write-Host "Node: $nodeOk"
    if ($pythonOk -and $nodeOk) { exit 0 }
    exit 1
}

if (-not $pythonOk) {
    Install-WingetPackage "Python.Python.3.12" "Python 3.12" "https://www.python.org/downloads/windows/"
}
if (-not $nodeOk) {
    Install-WingetPackage "OpenJS.NodeJS.LTS" "Node.js LTS" "https://nodejs.org/en/download"
}

Refresh-ProcessPath
if (-not (Test-PythonRuntime)) { throw "Python is still unavailable after installation. Restart the launcher and retry." }
if (-not (Test-NodeRuntime)) { throw "Node.js is still unavailable after installation. Restart the launcher and retry." }

$env:NQ_BOOTSTRAPPED = "1"
$buildScript = Join-Path $PSScriptRoot "..\build.bat"
& $buildScript
exit $LASTEXITCODE
