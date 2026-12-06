<#
.SYNOPSIS
Opens the Aether Quant web UI like an app: starts the API when it is not running, then opens the UI in its own window.

.DESCRIPTION
The API (`aq api`, port 8001) serves the built web UI (webui/dist) at /, so one process is enough. The window is a
Chromium "app" window (Edge, else Chrome): no tabs and no address bar. Without either, the default browser opens it.
The API is left running when the window closes; `-Stop` ends it.

    powershell -File scripts/aq_webui_app.ps1            # start if needed, open the window
    powershell -File scripts/aq_webui_app.ps1 -Stop      # stop the API this script started
    powershell -File scripts/aq_webui_app.ps1 -NoWindow  # start the API only (for checks)
    powershell -File scripts/make_webui_shortcut.ps1     # a Desktop shortcut that runs this
#>
param(
    [int]$Port = 8001,
    [switch]$Stop,
    [switch]$NoWindow
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$aq = Join-Path $root ".venv\Scripts\aq.exe"
$url = "http://127.0.0.1:$Port/"
$pidFile = Join-Path $env:LOCALAPPDATA "AetherQuant\webui-api.pid"

function Test-Api {
    try { return (Invoke-WebRequest "${url}api/health" -UseBasicParsing -TimeoutSec 2).StatusCode -eq 200 } catch { return $false }
}

if ($Stop) {
    if (Test-Path $pidFile) {
        $apiPid = [int](Get-Content $pidFile -Raw)
        & taskkill.exe /T /F /PID $apiPid | Out-Null   # /T: aq.exe is a shim that starts the real python
        Remove-Item $pidFile -ErrorAction SilentlyContinue
        Write-Host "stopped the API (pid $apiPid)"
    } else {
        Write-Host "no API started by this script"
    }
    exit 0
}

if (-not (Test-Path $aq)) { throw "$aq not found: run scripts/new_pc_setup.ps1 -Project first" }
if (-not (Test-Path (Join-Path $root "webui\dist\index.html"))) {
    throw "webui\dist is missing: run 'npm ci' and 'npm run build' in webui/ (aq migrate import brings it from the old machine)"
}

if (-not (Test-Api)) {
    $process = Start-Process $aq -ArgumentList "api", "--port", $Port, "--no-reload" -WorkingDirectory $root -WindowStyle Hidden -PassThru
    New-Item -ItemType Directory -Force (Split-Path $pidFile) | Out-Null
    Set-Content $pidFile $process.Id
    for ($i = 0; $i -lt 90 -and -not (Test-Api); $i++) { Start-Sleep -Seconds 1 }
    if (-not (Test-Api)) { throw "the API did not answer on $url within 90 s" }
}

if ($NoWindow) { Write-Host "API answering on $url"; exit 0 }

$browsers = @(
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe"
)
$browser = $browsers | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($browser) {
    # its own profile folder keeps the app window apart from the everyday browser
    $profile = Join-Path $env:LOCALAPPDATA "AetherQuant\app-profile"
    Start-Process $browser -ArgumentList "--app=$url", "--user-data-dir=`"$profile`"", "--window-size=1500,950"
} else {
    Start-Process $url
}
