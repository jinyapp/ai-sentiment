# net_split.ps1 - 本机出口分流（手机流量只给采集，办公仍走有线）
#
# 用法:
#   .\scripts\net_split.ps1 start     起本地代理 127.0.0.1:7891（出站绑手机网卡）
#   .\scripts\net_split.ps1 stop      停
#   .\scripts\net_split.ps1 status    看代理状态 + 三条出口 IP
#   .\scripts\net_split.ps1 ensure    没起就起（脚本里可当幂等调用）
#
# 与 net_egress.ps1 的区别：那个改路由表（整机切、需管理员、批跑期间全机吃手机流量）；
# 这个是本地代理（不动路由、不需管理员、只有显式走 127.0.0.1:7891 的请求走手机）。
#
# 谁在用 7891：config\egress.yaml 里的 slot（collect_social 注入 MediaCrawler 的
# MC_STATIC_PROXY_URL）。代理没起时采集侧会自动退回直连，不会白跑一轮。

param(
    [Parameter(Position = 0)][string]$Action = "status"
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"
$pidFile = Join-Path $root "logs\netbind.pid"
$logFile = Join-Path $root "logs\netbind.log"
$port = 7891

function Get-ProxyPid {
    if (-not (Test-Path $pidFile)) { return $null }
    $p = (Get-Content $pidFile -Raw).Trim()
    if (-not $p) { return $null }
    $proc = Get-Process -Id ([int]$p) -ErrorAction SilentlyContinue
    if ($proc -and $proc.ProcessName -like "python*") { return [int]$p }
    return $null
}

function Test-Port {
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $c.Connect("127.0.0.1", $port)
        $ok = $c.Connected
        $c.Close()
        return $ok
    } catch { return $false }
}

function Start-Proxy {
    if (Test-Port) { Write-Host "[net_split] 已在运行（127.0.0.1:$port）"; return }
    $env:TEMP = Join-Path $root ".tmp"
    $env:TMP = $env:TEMP
    New-Item -ItemType Directory -Force -Path (Split-Path $pidFile) | Out-Null
    $p = Start-Process -FilePath $py -ArgumentList "pipeline\netbind.py --serve --port $port" `
        -WorkingDirectory $root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $logFile -RedirectStandardError "$logFile.err"
    Set-Content -Path $pidFile -Value $p.Id -Encoding ascii
    Start-Sleep -Seconds 2
    if (Test-Port) {
        Write-Host "[net_split] 已启动 pid=$($p.Id) → 127.0.0.1:$port（手机流量）"
    } else {
        Write-Host "[net_split] 启动失败，看 logs\netbind.log"
        Get-Content $logFile -ErrorAction SilentlyContinue | Select-Object -Last 5
    }
}

function Stop-Proxy {
    $p = Get-ProxyPid
    if ($p) {
        Stop-Process -Id $p -Force -ErrorAction SilentlyContinue
        Write-Host "[net_split] 已停止 pid=$p"
    } else {
        Write-Host "[net_split] 没有在跑"
    }
    Remove-Item $pidFile -ErrorAction SilentlyContinue
}

function Show-Status {
    $on = Test-Port
    Write-Host ("[net_split] 代理 127.0.0.1:{0} : {1}" -f $port, $(if ($on) { "运行中" } else { "未启动" }))
    & $py (Join-Path $root "pipeline\netbind.py") --check
}

switch ($Action.ToLower()) {
    "start"  { Start-Proxy }
    "stop"   { Stop-Proxy }
    "restart" { Stop-Proxy; Start-Sleep 1; Start-Proxy }
    "ensure" { Start-Proxy }
    "status" { Show-Status }
    default  { Write-Host "用法: .\scripts\net_split.ps1 start|stop|restart|ensure|status" }
}