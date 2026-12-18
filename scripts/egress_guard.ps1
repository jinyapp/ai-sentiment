# egress_guard.ps1 - 出口守护（计划任务 ai-sentiment-egress-guard，每 5 分钟）
#
# 做两件事：
#   ① 手机出口代理 127.0.0.1:7891 存活自愈（2026-12-15 新增）；
#   ② 调 Invoke-EgressReconcile 回收/切换整机出口租约。典型场景：
#      - 拔插数据线后手机网卡重新拿到 metric=0 的默认路由 → 5 分钟内把出口收回办公网；
#      - 批次进程被强杀、finally 没跑 → 5 分钟内回收出口（健康检查那条是 30 分钟兜底）；
#      - 批次运行中掉回办公网（手机掉线又恢复）→ 切回手机。
#
# 无变更时不写日志、不发网络请求、不做任何写入 —— 办公网 + 无租约时直接退出。
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$root = Split-Path -Parent $PSScriptRoot
$py   = Join-Path $root ".venv\Scripts\python.exe"

# ============================================================
# ① 手机出口代理自愈（2026-12-15）
#
# config\egress.yaml 的 xhs-phone / wb-phone-fallback / dy-phone-fallback 三条槽位
# 全部指向 http://127.0.0.1:7891。该代理原先只在批次开头的 net_split.ps1 ensure 里
# 拉起一次，而 netbind 启动时如果手机网卡没有 IPv4（热点关了/数据线断了）会直接
# 放弃退出 —— 之后没有任何东西会重试。
#
# 后果（12-15 实测）：7891 未监听，phone_quota 显示手机流量当月只有 12-10 用过
# 963MB、此后每天 0MB；于是所有平台都落在办公网 IP 111.53.225.234 上，当天的
# xhs `216` / zhihu `461` / wb `blocked` 全是同一个 IP 被连续打的结果。
#
# 这里每 5 分钟探一次端口：没监听且手机网卡在位 → 补起；手机网卡不在 → 什么都不做
# （不能在没有手机出口时硬起代理，那会让采集被挡在一条没有出口的代理后面）。
# ============================================================
$bindPort = 7891
$guardLog = Join-Path $root "logs\egress_guard.log"
$statsPath = Join-Path $root "logs\netbind_stats.json"

function Test-BindPort {
    param([int]$Port)
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $iar = $c.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne(1500)) { $c.Close(); return $false }
        $c.EndConnect($iar)
        $ok = $c.Connected
        $c.Close()
        return $ok
    } catch { return $false }
}

function Write-GuardLog {
    param([string]$Msg)
    if ((Test-Path $guardLog) -and ((Get-Item $guardLog).Length -gt 2MB)) {
        Move-Item -Force $guardLog ($guardLog + ".old") -ErrorAction SilentlyContinue
    }
    "=== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $Msg ===" |
        Add-Content -Path $guardLog -Encoding utf8
}

# 手机网卡 IP（真源在 netbind.py 的 phone_cidrs，不在这里复制 CIDR 列表）
function Get-PhoneIp {
    try {
        return (& $py -c "import sys; sys.path.insert(0, r'$root\pipeline'); import netbind; print(netbind.phone_ip() or '')" 2>$null | Out-String).Trim()
    } catch { return "" }
}

# 代理健康 = 「能转发」，不是「端口能连上」。
# 2026-12-15 的僵尸进程（绑定 172.20.10.8、网卡早已不在）能完成 TCP 握手，
# 旧判据看到 $c.Connected=true 就认定健康，于是永不重起 —— 而实际每条请求
# 都在出站那一步抛 OSError，采集侧只看到 RemoteDisconnected。
# 判据分三层，日常只跑前两层（零成本）：
#   ① stats 里记的绑定 IP 必须还在本机   —— 抓僵尸，不需要任何网络动作
#   ② 端口必须能连上                     —— 抓进程已死
#   ③ 穿代理真打一次 CONNECT（--selftest）—— 只在①②有可疑迹象时才跑，
#      否则每 5 分钟都往手机出口发一次请求（手机流量按 MB 计费，没必要）
function Test-ProxyHealth {
    param([switch]$Deep)

    $boundIp = ""
    if (Test-Path $statsPath) {
        try { $boundIp = (Get-Content $statsPath -Raw | ConvertFrom-Json).phone_ip } catch { $boundIp = "" }
    }
    $ipGone = $false
    if ($boundIp) {
        $present = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                   Where-Object { $_.IPAddress -eq $boundIp }
        if (-not $present) { $ipGone = $true }
    }
    if ($ipGone) {
        return @{ ok = $false; why = "僵尸：绑定源地址 $boundIp 已不在本机" }
    }
    if (-not (Test-BindPort -Port $bindPort)) {
        return @{ ok = $false; why = "端口未监听" }
    }
    if (-not ($Deep -or $ipGone)) {
        return @{ ok = $true; why = "端口在位且绑定地址有效（未做穿透自检）" }
    }
    $env:PYTHONIOENCODING = "utf-8"
    $rc = 0
    try {
        $selfOut = (& $py (Join-Path $root "pipeline\netbind.py") --selftest 2>&1 | Out-String).Trim()
        $rc = $LASTEXITCODE
    } catch {
        $selfOut = $_.Exception.Message
        $rc = 9
    }
    if ($rc -eq 0) { return @{ ok = $true; why = "自检通过" } }
    return @{ ok = $false; why = "转发自检失败(rc=$rc)：$selfOut" }
}

# 子进程输出统一落到独立文件，不混进上面那份 UTF-8 日志。
# net_split.ps1 经 powershell.exe 调用时，子进程 stdout 默认按控制台编码（GBK/UTF-16）
# 写出，跟父进程的 UTF-8 追加混在同一文件里会变成不可读的乱码（12-15 实测）。
$splitLog = Join-Path $root "logs\net_split_guard.log"
$flag = Join-Path $root "logs\.egress_guard_nophone"

$phoneIp = Get-PhoneIp
if (-not $phoneIp) {
    # 手机网卡不在位：这条链路本来就走不通，守护不插手、不写入、不刷日志
    # （只在状态翻转时记一行）。注意也不能在这里把代理停掉——net_egress 整机切
    # 路径（脚本里会临时摘掉网卡检测）可能正需要它。
    if (-not (Test-Path $flag)) {
        Write-GuardLog "手机网卡不在位（热点/数据线断）→ 不补起代理，等网卡恢复"
        New-Item -ItemType File -Force -Path $flag | Out-Null
    }
    $health = @{ ok = $false; why = "手机网卡不在位（本链路不可用，非故障）" }
} else {
    if (Test-Path $flag) { Remove-Item -Force $flag -ErrorAction SilentlyContinue }
    $health = Test-ProxyHealth
}

if ($phoneIp -and -not $health.ok) {
    Write-GuardLog "代理不健康（$($health.why)）→ 处理"

    # 先把不健康的进程收掉：僵尸占着 7891，net_split.ps1 ensure 会因为「端口在用」直接返回，
    # 形成「自愈每次都空转」。
    if (Test-BindPort -Port $bindPort) {
        try {
            & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "net_split.ps1") stop 2>&1 | Out-Null
            Start-Sleep -Milliseconds 800
        } catch {
            Write-GuardLog "停止旧代理失败：$($_.Exception.Message)"
        }
    }

    Write-GuardLog "手机网卡 $phoneIp 在位 → 补起代理"
    # 代理的环境变量清理在 net_split.ps1 里做（那里是所有调用方的公共入口）。
    # 这里只负责「判健康 → 收掉 → 补起 → 复核」。
    try {
        # 子进程 stdout 在 PS5.1 下按控制台编码写，直接 >> 追加是乱码；
        # 先收进变量再以 UTF-8 落盘（诊断用，不需要保留原始字节）
        $env:PYTHONIOENCODING = "utf-8"
        $splitOut = & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot "net_split.ps1") ensure 2>&1 | Out-String
        ("[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss'), $splitOut.Trim()) |
            Add-Content -Path $splitLog -Encoding utf8
        Start-Sleep -Seconds 2
        # 刚补起，必须深检一次：只有真能转发才算恢复
        $health2 = Test-ProxyHealth -Deep
        if ($health2.ok) {
            Write-GuardLog "代理已恢复且转发正常（127.0.0.1:$bindPort）"
        } else {
            Write-GuardLog "代理仍不可用（$($health2.why)），看 logs\netbind.log 与 netbind.log.err"
        }
    } catch {
        Write-GuardLog "拉起代理失败：$($_.Exception.Message)"
    }
}

# ============================================================
# ② 整机出口租约对账
# ============================================================
. (Join-Path $PSScriptRoot "egress_lib.ps1")

$st = Get-EgressStatus
$lease = Read-EgressLease

# 稳态：出口在办公网、没有批次持有租约、也没有手动 pin → 无事可做
# 注意必须同时检查 v6Leak：办公网没有 IPv6 默认路由，手机那条是唯一候选，
# v4 已在办公网时若 v6 仍是 256，双栈站点（微博等）照样从手机出去。
if ($st.routeMode -eq "office" -and -not $st.v6Leak -and $lease.holders.Count -eq 0 -and -not $lease.pin) { exit 0 }

Invoke-EgressReconcile
exit 0
