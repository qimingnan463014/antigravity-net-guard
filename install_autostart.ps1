param(
    [switch]$StartNow
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$vbsPath = Join-Path $scriptDir "start_guard.vbs"
if (-not (Test-Path $vbsPath)) {
    throw "未找到启动脚本: $vbsPath"
}

$startupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$shortcutPath = Join-Path $startupDir "AntigravityNetGuard.lnk"

$wsh = New-Object -ComObject WScript.Shell
$shortcut = $wsh.CreateShortcut($shortcutPath)
$shortcut.TargetPath = "wscript.exe"
$shortcut.Arguments = "`"$vbsPath`""
$shortcut.WorkingDirectory = $scriptDir
$shortcut.Description = "Antigravity Net Guard - 自动换网守护托盘"
$shortcut.WindowStyle = 7
$shortcut.Save()

Write-Host "已创建开机自启快捷方式: $shortcutPath" -ForegroundColor Green

if ($StartNow) {
    Start-Process -FilePath "wscript.exe" -ArgumentList "`"$vbsPath`"" -WorkingDirectory $scriptDir
    Write-Host "已立即在后台启动 Antigravity Net Guard（请查看右下角系统托盘）。" -ForegroundColor Cyan
}
