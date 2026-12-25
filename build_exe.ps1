$ErrorActionPreference = "Stop"
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $scriptDir

$py = (Get-Command python -ErrorAction SilentlyContinue | Where-Object { $_.Source -notmatch 'WindowsApps' } | Select-Object -First 1 -ExpandProperty Source)
if (-not $py) { throw "Python not found in PATH" }

Write-Host "Building standalone AntigravityNetGuard.exe with $py ..." -ForegroundColor Cyan
& $py -c "from pathlib import Path; from tray_app import ensure_tray_icons; ensure_tray_icons(Path('assets'))"
$icoPath = Join-Path $scriptDir "assets\icon_green.ico"

& $py -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --noconsole `
    --exclude-module numpy `
    --exclude-module scipy `
    --exclude-module matplotlib `
    --exclude-module tkinter `
    --exclude-module pytest `
    --name "AntigravityNetGuard" `
    --icon "$icoPath" `
    tray_app.py

Write-Host "Done! Executable: $(Join-Path $scriptDir 'dist\AntigravityNetGuard.exe')" -ForegroundColor Green
