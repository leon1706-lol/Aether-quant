<#
.SYNOPSIS
Sets up a new Windows machine for Aether Quant: reports what is missing, installs the tools, and builds the project's environment.

.DESCRIPTION
-Check (the default) only reports: each tool, its version, the NVIDIA driver, WSL2, the .wslconfig memory line, the power plan.
-InstallTools installs the missing tools with winget. It never passes the agreement flags: winget asks you to accept each
license yourself. The NVIDIA driver is not installed here (nvidia.com/drivers or the NVIDIA App).
-Project clones the repository (or reads a git bundle written by `aq migrate export`), makes .venv with the chosen Python,
installs the hash-locked GPU set (requirements/lock/gpu.txt, then the project itself), installs the hooks, and runs `aq doctor`
and `aq hardware show`. Every step checks before it acts, so the script can run again.

    powershell -File scripts/new_pc_setup.ps1                                  # -Check
    powershell -File scripts/new_pc_setup.ps1 -InstallTools [-WithBuildTools]
    powershell -File scripts/new_pc_setup.ps1 -Project -RepoPath D:\aether [-FromBundle E:\aq-transfer\repo.bundle] [-WithBuildTools]

The next steps (migrate import, aq hardware verify) are printed at the end of -Project and are in docs/getting-started/new-machine.md.
#>
param(
    [switch]$Check,
    [switch]$InstallTools,
    [switch]$Project,
    [string]$RepoPath = "",
    [string]$PythonVersion = "3.14",
    [switch]$WithBuildTools,
    [string]$FromBundle = "",
    [string]$Remote = "leon1706-lol/Aether-quant"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# CUDA 13.2 builds of torch (requirements/lock/gpu.txt); NVIDIA publishes no Windows minimum for 13.x, so R595 or newer is the target.
$MinDriverMajor = 595

$Tools = @(
    @{ Name = "winget"; Command = "winget"; Id = ""; Version = "--version" },
    @{ Name = "git"; Command = "git"; Id = "Git.Git"; Version = "--version" },
    @{ Name = "gh"; Command = "gh"; Id = "GitHub.cli"; Version = "--version" },
    @{ Name = "uv"; Command = "uv"; Id = "astral-sh.uv"; Version = "--version" },
    @{ Name = "docker"; Command = "docker"; Id = "Docker.DockerDesktop"; Version = "--version" }
)

function Get-ToolVersion([string]$Command, [string]$VersionArg) {
    if (-not (Get-Command $Command -ErrorAction SilentlyContinue)) { return $null }
    try { return ((& $Command $VersionArg 2>&1 | Select-Object -First 1) | Out-String).Trim() } catch { return "installed" }
}

function Get-PythonPath([string]$Version) {
    if (-not (Get-Command py -ErrorAction SilentlyContinue)) { return $null }
    try {
        $path = (& py "-$Version" -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
        if ($path) { return $path.Trim() }
    } catch { return $null }
    return $null
}

function Get-DriverVersion {
    if (-not (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) { return $null }
    try { return ((& nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>$null | Select-Object -First 1) | Out-String).Trim() } catch { return $null }
}

function Get-Report {
    $rows = @()
    foreach ($tool in $Tools) {
        $version = Get-ToolVersion $tool.Command $tool.Version
        $rows += [pscustomobject]@{ Item = $tool.Name; Status = $(if ($version) { "ok" } else { "missing" }); Detail = $(if ($version) { $version } else { "winget install --id $($tool.Id) -e" }) }
    }
    $python = Get-PythonPath $PythonVersion
    $rows += [pscustomobject]@{ Item = "python $PythonVersion"; Status = $(if ($python) { "ok" } else { "missing" }); Detail = $(if ($python) { $python } else { "winget install --id Python.Python.$PythonVersion -e" }) }
    $driver = Get-DriverVersion
    if (-not $driver) {
        $rows += [pscustomobject]@{ Item = "NVIDIA driver"; Status = "missing"; Detail = "install it from nvidia.com/drivers or the NVIDIA App (this script does not)" }
    } else {
        $major = 0
        [void][int]::TryParse(($driver -split "\.")[0], [ref]$major)
        $rows += [pscustomobject]@{ Item = "NVIDIA driver"; Status = $(if ($major -ge $MinDriverMajor) { "ok" } else { "old" }); Detail = "$driver (CUDA 13.2 builds want R$MinDriverMajor or newer)" }
    }
    $wsl = $null
    if (Get-Command wsl -ErrorAction SilentlyContinue) { try { $wsl = (((& wsl --status 2>&1 | Select-Object -First 1) | Out-String) -replace "`0", "").Trim() } catch { $wsl = $null } }
    $rows += [pscustomobject]@{ Item = "WSL2"; Status = $(if ($wsl) { "ok" } else { "missing" }); Detail = $(if ($wsl) { $wsl } else { "wsl --install (Docker Desktop needs it)" }) }
    $wslconfig = Join-Path $env:USERPROFILE ".wslconfig"
    $memory = $null
    if (Test-Path $wslconfig) { $memory = (Select-String -Path $wslconfig -Pattern "^\s*memory\s*=" -ErrorAction SilentlyContinue | Select-Object -First 1) }
    $rows += [pscustomobject]@{ Item = ".wslconfig memory"; Status = $(if ($memory) { "ok" } else { "unset" }); Detail = $(if ($memory) { $memory.Line.Trim() } else { "add [wsl2] memory=16GB to $wslconfig for Lean backtests" }) }
    $plan = $null
    if (Get-Command powercfg -ErrorAction SilentlyContinue) { try { $plan = ((& powercfg /getactivescheme 2>$null | Select-Object -First 1) | Out-String).Trim() } catch { $plan = $null } }
    $rows += [pscustomobject]@{ Item = "power plan"; Status = "info"; Detail = $(if ($plan) { $plan } else { "unknown" }) }
    if ($WithBuildTools) {
        $vswhere = Join-Path ${env:ProgramFiles(x86)} "Microsoft Visual Studio\Installer\vswhere.exe"
        $tools = $null
        if (Test-Path $vswhere) { $tools = (& $vswhere -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath | Select-Object -First 1) }
        $rows += [pscustomobject]@{ Item = "VS Build Tools (C++)"; Status = $(if ($tools) { "ok" } else { "missing" }); Detail = $(if ($tools) { $tools } else { "winget install --id Microsoft.VisualStudio.2022.BuildTools -e" }) }
    }
    return $rows
}

function Install-Tool([string]$Id) {
    # No agreement flags on purpose: winget shows each license and you accept it yourself.
    Write-Host "winget install --id $Id -e"
    & winget install --id $Id -e
}

function Install-MissingTools {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { throw "winget is missing: install the App Installer from the Microsoft Store, then run this again" }
    foreach ($tool in $Tools) {
        if ($tool.Id -and -not (Get-ToolVersion $tool.Command $tool.Version)) { Install-Tool $tool.Id }
    }
    if (-not (Get-PythonPath $PythonVersion)) { Install-Tool "Python.Python.$PythonVersion" }
    if ($WithBuildTools) { Install-Tool "Microsoft.VisualStudio.2022.BuildTools" }
    Write-Host "Open a new terminal so the PATH changes apply, start Docker Desktop once, then run this script with -Project."
}

function Invoke-Checked([string]$Description, [scriptblock]$Command) {
    Write-Host "== $Description"
    & $Command
    if ($LASTEXITCODE -ne 0) { throw "$Description failed (exit $LASTEXITCODE)" }
}

function Initialize-Project {
    if (-not $RepoPath) { throw "-Project needs -RepoPath <the folder for the project>" }
    $python = Get-PythonPath $PythonVersion
    if (-not $python) { throw "Python $PythonVersion is not installed: run with -InstallTools first" }
    if (-not (Test-Path (Join-Path $RepoPath ".git"))) {
        if ($FromBundle) {
            # LF on every checkout: Git for Windows' default (autocrlf=true) writes CRLF, which changes the sha256 of pinned files such as ml/target_weights.csv
            Invoke-Checked "git clone $FromBundle" { git clone -c core.autocrlf=false -c core.eol=lf $FromBundle $RepoPath }
            Invoke-Checked "point origin at GitHub" { git -C $RepoPath remote set-url origin "https://github.com/$Remote.git" }
        } else {
            Invoke-Checked "gh repo clone $Remote" { gh repo clone $Remote $RepoPath -- -c core.autocrlf=false -c core.eol=lf }
        }
    } else {
        Write-Host "== $RepoPath already holds a repository: left as it is"
    }
    Set-Location $RepoPath
    $venv = Join-Path $RepoPath ".venv"
    $venvPython = Join-Path $venv "Scripts\python.exe"
    if (-not (Test-Path $venvPython)) { Invoke-Checked "python -m venv .venv" { & $python -m venv $venv } }
    Invoke-Checked "install the hash-locked GPU set" { & $venvPython -m pip install --require-hashes -r requirements/lock/gpu.txt }
    Invoke-Checked "install the project (editable, no dependencies)" { & $venvPython -m pip install --no-deps -e . }
    Invoke-Checked "install the git hooks" { & $venvPython scripts/install_hooks.py }
    if ($WithBuildTools) {
        Invoke-Checked "build the C++ accelerator's tools (hash-locked)" { & $venvPython -m pip install --require-hashes -r requirements/lock/build-ext.txt }
        Invoke-Checked "build the C++ accelerator" { & $venvPython -m pip install --no-deps --no-build-isolation -e ./cpp_inference_ext }
    }
    $aq = Join-Path $venv "Scripts\aq.exe"
    Invoke-Checked "aq doctor" { & $aq doctor }
    Invoke-Checked "aq hardware show" { & $aq hardware show }
    Write-Host ""
    Write-Host "Next (docs/getting-started/new-machine.md):"
    Write-Host "  1. aq migrate import --source <drive>\aq-transfer --repo $RepoPath --yes ; aq migrate verify --manifest <drive>\aq-transfer\manifest.json"
    Write-Host "  2. aq hardware verify ; aq bench train --matrix --save ; aq hardware profile --set workstation"
    Write-Host "  3. aq test --workers N (N from aq doctor)"
}

if ($InstallTools) {
    Install-MissingTools
} elseif ($Project) {
    Initialize-Project
} else {
    Get-Report | Format-Table -AutoSize | Out-String | Write-Host
    Write-Host "Report only. -InstallTools installs the missing tools; -Project -RepoPath <dir> builds the project."
}
exit 0
