param(
    [switch]$StopRunning
)

$ErrorActionPreference = "Stop"

$startupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
$shortcutPath = Join-Path $startupDir "AntigravityNetGuard.lnk"

if (Test-Path $shortcutPath) {
    Remove-Item -Path $shortcutPath -Force
    Write-Host "已移除开机自启快捷方式: $shortcutPath" -ForegroundColor Green
} else {
    Write-Host "未找到开机自启快捷方式，无需移除。" -ForegroundColor Yellow
}

if ($StopRunning) {
    $procs = Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and $_.CommandLine -like "*antigravity-net-guard*tray_app.py*"
    }
    foreach ($p in $procs) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
            Write-Host "已停止运行中的进程 PID=$($p.ProcessId)" -ForegroundColor Cyan
        } catch {
            Write-Warning "无法停止进程 PID=$($p.ProcessId): $_"
        }
    }
}
