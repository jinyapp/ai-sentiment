# gov_console_keepalive.ps1 - 事件治理台（8787）常驻守护（2026-12-16）
#
# 为什么需要它：从会话/工具里后台拉起的 gov_server 会随父进程清理被杀（实测启动 55 秒即退出，
# 退出码 127）。改成计划任务跑这个守护脚本：进程退出 5 秒自动重拉，登录后自启。
# 注册/启动：powershell -File scripts\register_console_task.ps1
# 手动停：Stop-Process 结束对应 python 进程后任务会自动重拉 —— 要彻底停先 Disable-ScheduledTask。

$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$env:TEMP = Join-Path $root ".tmp"
$env:TMP  = $env:TEMP
$env:PYTHONIOENCODING = "utf-8"
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

$py   = Join-Path $root ".venv\Scripts\python.exe"
$gov  = Join-Path $root "scripts\gov_server.py"
$port = 8787
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Test-Port([int]$p, [int]$timeoutMs = 1200) {
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $iar = $c.BeginConnect("127.0.0.1", $p, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($timeoutMs)) { $c.Close(); return $false }
        $ok = $c.Connected; $c.Close(); return $ok
    } catch { return $false }
}

while ($true) {
    if (Test-Port $port) {
        Start-Sleep -Seconds 15
        continue
    }
    $stamp = Get-Date -Format "yyyy-MM-dd_HHmmss"
    $out = Join-Path $logDir "gov_server_keepalive.out"
    $err = Join-Path $logDir "gov_server_keepalive.err"
    try {
        # 2026-12-16 实测：**必须用 python.exe，不能用 pythonw.exe**。
        # pythonw 是 GUI 子系统程序，没有控制台/标准句柄，本机拉起后
        # stderr 只留一句 "warning: Making stdin inheritable failed" 就退出，
        # 服务根本起不来（8787 一直空着，日志里看不出所以然）。
        # python.exe + -WindowStyle Hidden + 重定向到文件 才是稳的。
        $p = Start-Process -FilePath $py `
            -ArgumentList @($gov, "--port", "$port") `
            -WorkingDirectory $root -WindowStyle Hidden `
            -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
        $p.WaitForExit()
    } catch {
        Add-Content -Path $err -Value ("[" + $stamp + "] keepalive error: " + $_.Exception.Message)
    }
    Start-Sleep -Seconds 5
}
