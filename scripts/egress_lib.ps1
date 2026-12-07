# egress_lib.ps1 - 采集出口租约库（2026-10-19）
#
# 作用：批次运行期间把默认出口切到手机 USB 网卡（运营商 IP），批次结束后自动切回办公网。
#
# 【为什么不用 Set-NetIPInterface】
#   实测 iPhone（Apple Mobile Device Ethernet，网卡名「以太网 4」）忽略 InterfaceMetric，
#   把网卡 metric 设成 9000 后默认路由的 RouteMetric 仍是 0，出口切不回去（旧 office 动作失效）。
#   可行做法是直接改路由条目：Set-NetRoute -PolicyStore ActiveStore -RouteMetric N，约 1~3 秒生效。
#
# 【为什么要管 IPv6】
#   手机会下发一条 ::/0 默认路由（2408:8427:… 联通），办公网没有 IPv6 默认路由。
#   只切 IPv4 的话，微博这类双栈站点仍会被 Windows 优先送进手机。所以两个协议族一起改。
#
# 【租约模型】
#   多个任务可同时持有出口（00:00 全量要跑 6~8h，其间 wb-city-hot / 18:00 增量也会跑）。
#   每进入一个任务 +1 个持有者，退出 -1；最后一个持有者退出才把出口还给办公网。
#   进程被强杀/重启时 finally 不执行 → 下次 Enter 或 Reconcile 时按 pid 存活情况清理僵尸持有者。
#   Reconcile 由健康检查（每 30 分钟）调用，是「出口卡在手机」的兜底回收。
#
# 依赖：Windows 10+ 自带 curl.exe（必须用独立进程取出口 IP，PowerShell 的
#       Invoke-RestMethod 会复用连接池，切换后可能读到旧出口，误判成「没切成功」）。

$script:EgressRoot  = Split-Path -Parent $PSScriptRoot
$script:LeaseFile   = Join-Path $script:EgressRoot "logs\.egress_lease.json"
$script:StateFile   = Join-Path $script:EgressRoot "logs\.egress_state.json"
$script:EgressLog   = Join-Path $script:EgressRoot "logs\egress.log"
$script:MutexName   = "Global\ai-sentiment-egress"
$script:OfficeIp    = "111.53.225.234"     # 办公出口（太原移动），用于识别「走错了」
$script:AlertGapHrs = 6                     # 同类入口告警最小间隔
# 批次流量计量基线（2026-10-21）：Enter 记手机网卡计数器，Exit 差分出本批真实流量
$script:TrafficFile = Join-Path $script:EgressRoot "logs\.egress_traffic.json"

function Get-PhoneTrafficBytes {
    # 手机网卡的累计收发字节数。注意：本机 Get-NetAdapterStatistics 不返回手机网卡行
    # （实测 2026-10-21 只有 以太网/vEthernet 两行，且无 ifIndex 属性），
    # 所以走 .NET NetworkInterface.GetIPStatistics()（同为 IF-MIB ifIn/OutOctets 口径）。
    $out = @{ received = [int64]0; sent = [int64]0; found = $false }
    foreach ($ni in [System.Net.NetworkInformation.NetworkInterface]::GetAllNetworkInterfaces()) {
        if ($ni.OperationalStatus -ne [System.Net.NetworkInformation.OperationalStatus]::Up) { continue }
        if ($ni.Description -notmatch "Remote NDIS|RNDIS|Mobile Broadband|WWAN|Cellular|Apple Mobile Device" -and
            $ni.Name -notmatch "USB|手机|RNDIS") { continue }
        $st = $ni.GetIPStatistics()
        $out.received += [int64]$st.BytesReceived
        $out.sent     += [int64]$st.BytesSent
        $out.found = $true
    }
    if (-not $out.found) { return $null }
    return @{ received = $out.received; sent = $out.sent }
}

function Write-TrafficBaseline {
    param([string]$Job)
    try {
        if (Test-Path $script:TrafficFile) { return }   # 已有持有者记过基线，不动（保证并发批次差分正确）
        $t = Get-PhoneTrafficBytes
        if (-not $t) { return }
        @{ job = $Job; tick = (Get-Date).Ticks; received = $t.received; sent = $t.sent } |
            ConvertTo-Json | Set-Content -Path $script:TrafficFile -Encoding utf8
    } catch { }
}

function Read-TrafficDelta {
    # 返回 @{receivedMB=..; sentMB=..} 并把基线推进到当前值；基线缺失/计数器重置返回 $null
    try {
        if (-not (Test-Path $script:TrafficFile)) { return $null }
        $base = Get-Content $script:TrafficFile -Raw | ConvertFrom-Json
        $now = Get-PhoneTrafficBytes
        if (-not $now) { return $null }
        if ($now.received -lt $base.received -or $now.sent -lt $base.sent) {
            # 网卡重连导致计数器清零，本段不可测，重建基线
            @{ job = ""; tick = (Get-Date).Ticks; received = $now.received; sent = $now.sent } |
                ConvertTo-Json | Set-Content -Path $script:TrafficFile -Encoding utf8
            return $null
        }
        $d = @{
            receivedMB = [math]::Round(($now.received - $base.received) / 1MB, 1)
            sentMB     = [math]::Round(($now.sent - $base.sent) / 1MB, 1)
        }
        @{ job = ""; tick = (Get-Date).Ticks; received = $now.received; sent = $now.sent } |
            ConvertTo-Json | Set-Content -Path $script:TrafficFile -Encoding utf8
        return $d
    } catch { return $null }
}

function Write-EgressLog {
    param([string]$Message, [string]$LogFile = "")
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Message
    try {
        if ((Test-Path $script:EgressLog) -and ((Get-Item $script:EgressLog).Length -gt 2MB)) {
            Move-Item -Force $script:EgressLog ($script:EgressLog + ".old")
        }
        Add-Content -Path $script:EgressLog -Value $line -Encoding utf8
        if ($LogFile) { Add-Content -Path $LogFile -Value ("[egress] " + $Message) -Encoding utf8 }
    } catch { }
}

function Get-PhoneAdapter {
    # 安卓: Remote NDIS / RNDIS；iPhone: Apple Mobile Device Ethernet（必须显式匹配描述）
    @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object {
        $_.Status -eq "Up" -and (
            $_.InterfaceDescription -match "Remote NDIS|RNDIS|Mobile Broadband|WWAN|Cellular|Apple Mobile Device" -or
            $_.Name -match "USB|手机|RNDIS"
        )
    })
}

function Get-EgressStatus {
    # 只读路由表判断「默认路由指向谁」，不产生网络请求
    # 注意：CIM 网卡对象没有 .Count 属性（PS5.1 下 $phone.Count 为 $null），必须用 @() 包一层
    $phone = @(Get-PhoneAdapter)
    $phoneIdx = @($phone | ForEach-Object { $_.ifIndex })
    # 排除 TAP/虚拟网卡：cfw-tap 这类 Clash 遗留适配器会带 metric=1 的默认路由，
    # 其网关实际不可达（内核跳过），但会与手机路由 metric 同值且排序在前，
    # 导致「实际走手机却被判定成 office」→ 守护空转、出口悄悄留在手机。
    $r4 = @(Get-NetRoute -DestinationPrefix "0.0.0.0/0" -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceAlias -notmatch '(?i)tap|clash|wintun|tun\d|vEthernet|Loopback' } |
        Sort-Object RouteMetric)
    $r6 = @(Get-NetRoute -DestinationPrefix "::/0" -AddressFamily IPv6 -ErrorAction SilentlyContinue |
        Where-Object { $_.InterfaceAlias -notmatch '(?i)tap|clash|wintun|tun\d|vEthernet|Loopback' } |
        Sort-Object RouteMetric)
    $top4 = $r4 | Select-Object -First 1
    $mode = "office"
    if ($top4 -and ($phoneIdx -contains $top4.ifIndex)) { $mode = "phone" }
    # IPv6 泄漏：办公网没有 v6 默认路由，手机那条是唯一候选 → 双栈站点（微博等）会从手机出去。
    # 手机 v6 路由必须被抬到 9000 才算真正「走办公网」；DHCP/RA 刷新会把它重建回 256，需每轮复查。
    $top6 = $r6 | Select-Object -First 1
    $v6Leak = [bool]($top6 -and ($phoneIdx -contains $top6.ifIndex) -and ([int]$top6.RouteMetric -lt 9000))
    return @{
        routeMode    = $mode
        v6Leak       = $v6Leak
        phonePresent = ($phone.Length -gt 0)
        phoneName    = (@($phone | ForEach-Object { $_.Name }) -join ",")
        v4           = (@($r4 | ForEach-Object { "$($_.InterfaceAlias)=$([int]$_.RouteMetric)" }) -join " ")
        v6           = (@($r6 | ForEach-Object { "$($_.InterfaceAlias)=$([int]$_.RouteMetric)" }) -join " ")
    }
}

function Set-EgressMode {
    param([ValidateSet("phone", "office")][string]$Mode)
    $phone = @(Get-PhoneAdapter)
    $res = @{ mode = $Mode; applied = $false; error = $null; adapter = "" }
    if ($phone.Length -eq 0) { $res.error = "no phone adapter"; return $res }

    # 手机出口: v4/v6 默认路由 metric 0（比办公网 256 小）
    # 办公出口: 抬到 9000（办公网 256 胜出；IPv6 办公网没有默认路由 → IPv6 直接不可用，回落 IPv4）
    $metric = 0
    if ($Mode -eq "office") { $metric = 9000 }

    foreach ($a in $phone) {
        try {
            foreach ($r in @(Get-NetRoute -DestinationPrefix "0.0.0.0/0" -AddressFamily IPv4 -InterfaceIndex $a.ifIndex -ErrorAction SilentlyContinue)) {
                Set-NetRoute -DestinationPrefix "0.0.0.0/0" -InterfaceIndex $a.ifIndex -NextHop $r.NextHop -RouteMetric $metric -PolicyStore ActiveStore -ErrorAction Stop
            }
            foreach ($r in @(Get-NetRoute -DestinationPrefix "::/0" -AddressFamily IPv6 -InterfaceIndex $a.ifIndex -ErrorAction SilentlyContinue)) {
                Set-NetRoute -DestinationPrefix "::/0" -InterfaceIndex $a.ifIndex -NextHop $r.NextHop -RouteMetric $metric -PolicyStore ActiveStore -ErrorAction Stop
            }
            $res.applied = $true
            $res.adapter = $a.Name
        } catch {
            $res.error = $_.Exception.Message
        }
    }
    return $res
}

function Get-CurlPath {
    # 2026-12-07：pwsh 会话的 PATH 可能不含 System32，`& curl.exe` 会直接 CommandNotFound，
    # 表现为「实测出口」整列为空（切换判定因此失去唯一实据）。这里显式落到 System32。
    $cmd = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $p = Join-Path $env:SystemRoot "System32\curl.exe"
    if (Test-Path $p) { return $p }
    return $null
}

function Get-PublicInfo {
    # 用独立 curl 进程取出口，避开 PowerShell 连接复用导致的误判。
    # 切换路由的瞬间可能失败，故重试 3 轮；取不到返回 ip=$null（调用方不得据此判断"走错出口"）。
    $curl = Get-CurlPath
    if (-not $curl) { return @{ ip = $null; isp = $null; region = $null } }
    for ($i = 0; $i -lt 3; $i++) {
        try {
            $raw = & $curl -s --max-time 6 "http://ip-api.com/json/?fields=status,query,isp,regionName" 2>$null
            if ($raw) {
                $j = $raw | ConvertFrom-Json
                if ($j.status -eq "success" -and $j.query) {
                    return @{ ip = $j.query; isp = $j.isp; region = $j.regionName }
                }
            }
        } catch { }
        try {
            $t = & $curl -s --max-time 6 "http://myip.ipip.net" 2>$null
            if ($t) {
                $ip = ($t -replace "(?s).*?IP\s*[：:]\s*([0-9]{1,3}(\.[0-9]{1,3}){3}).*", '$1')
                if ($ip -match "^\d{1,3}(\.\d{1,3}){3}$") {
                    return @{ ip = $ip; isp = $t.Trim(); region = "" }
                }
            }
        } catch { }
        Start-Sleep -Milliseconds 800
    }
    return @{ ip = $null; isp = $null; region = $null }
}

function Test-OfficeEgress {
    param($Info, [string]$RouteMode = "")
    if (-not $Info -or -not $Info.ip) { return $false }
    if ($Info.ip -eq $script:OfficeIp) { return $true }
    # 2026-12-07：手机是太原移动卡、办公网也是太原移动宽带，ISP 字符串完全一样，
    # 用 isp 判断「切手机失败」会把一次成功的切换误报成失败（并触发告警邮件）。
    # 路由已经在手机上时，只要出口 IP 不是办公 IP 就是切换成功。
    if ($RouteMode -eq "phone") { return $false }
    if ($Info.isp -match "China Mobile|中国移动") { return $true }
    return $false
}

function Send-EgressAlert {
    param([string]$Subject, [string]$Body)
    try {
        $st = Read-EgressState
        $last = $st.lastAlertTs
        if ($last) {
            $age = (New-TimeSpan -Start ([datetime]$last) -End (Get-Date)).TotalHours
            if ($age -lt $script:AlertGapHrs) { Write-EgressLog "告警抑制: 距上次出口告警 $([math]::Round($age,1))h < $($script:AlertGapHrs)h"; return }
        }
        $py = Join-Path $script:EgressRoot ".venv\Scripts\python.exe"
        $tmp = Join-Path $env:TEMP ("egress_alert_" + [guid]::NewGuid().ToString("N") + ".md")
        [System.IO.File]::WriteAllText($tmp, $Body, (New-Object System.Text.UTF8Encoding($false)))
        & $py (Join-Path $script:EgressRoot "pipeline\notify.py") --subject $Subject --file $tmp 2>&1 | Out-Null
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
        $st.lastAlertTs = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
        Save-EgressState $st
        Write-EgressLog "已发送出口告警邮件: $Subject"
    } catch {
        Write-EgressLog "出口告警发送失败: $($_.Exception.Message)"
    }
}

function Read-EgressLease {
    $lease = @{ holders = @{}; pin = $null }
    if (-not (Test-Path $script:LeaseFile)) { return $lease }
    try {
        $j = Get-Content -Path $script:LeaseFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($j.pin) { $lease.pin = [string]$j.pin }
        if ($j.holders) {
            foreach ($p in $j.holders.PSObject.Properties) {
                $lease.holders[$p.Name] = @{
                    pid       = [int]$p.Value.pid
                    started   = [string]$p.Value.started
                    procStart = [long]$p.Value.procStart
                }
            }
        }
    } catch { }
    return $lease
}

function Save-EgressLease {
    param($Lease)
    try {
        $obj = @{
            holders = $Lease.holders
            pin     = $Lease.pin
            updated = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
        }
        ($obj | ConvertTo-Json -Depth 6) | Set-Content -Path $script:LeaseFile -Encoding UTF8
    } catch { }
}

function Remove-StaleHolders {
    param($Lease)
    $dropped = @()
    foreach ($k in @($Lease.holders.Keys)) {
        $h = $Lease.holders[$k]
        $alive = $false
        try {
            $p = Get-Process -Id $h.pid -ErrorAction Stop
            if ($h.procStart -gt 0 -and $p.StartTime.Ticks -ne $h.procStart) { $alive = $false } else { $alive = $true }
        } catch { $alive = $false }
        if (-not $alive) { $Lease.holders.Remove($k); $dropped += $k }
    }
    return $dropped
}

function Read-EgressState {
    if (-not (Test-Path $script:StateFile)) { return @{} }
    try { return (Get-Content -Path $script:StateFile -Raw -Encoding UTF8 | ConvertFrom-Json) } catch { return @{} }
}

function Save-EgressState {
    param($State)
    try { ($State | ConvertTo-Json -Depth 5) | Set-Content -Path $script:StateFile -Encoding UTF8 } catch { }
}

function Invoke-WithEgressLock {
    param([scriptblock]$Body)
    $m = $null
    try {
        $m = New-Object System.Threading.Mutex($false, $script:MutexName)
        [void]$m.WaitOne(20000)
    } catch {
        $m = $null
    }
    try {
        & $Body
    } finally {
        if ($m) { try { $m.ReleaseMutex() } catch { } ; $m.Dispose() }
    }
}

function Enter-CrawlerEgress {
    param([string]$Job, [string]$LogFile = "")
    Invoke-WithEgressLock {
        $lease = Read-EgressLease
        $dropped = Remove-StaleHolders $lease
        if ($dropped.Count -gt 0) { Write-EgressLog ("清理僵尸持有者: " + ($dropped -join ",")) $LogFile }

        $lease.holders[$Job] = @{
            pid       = $PID
            started   = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
            procStart = (Get-Process -Id $PID).StartTime.Ticks
        }
        $lease.pin = $null
        Save-EgressLease $lease

        $r = Set-EgressMode -Mode "phone"
        Start-Sleep -Seconds 2
        # 非管理员会话改不了路由（Set-NetRoute 报「拒绝访问」），改由 egress-guard（管理员，
        # 5 分钟一跳）接管。所以这里不能立刻判失败并发告警——2026-12-07 补采时就因为抢在
        # guard 之前判定，误发了一封「切手机失败」。改为最多等 150 秒让 guard 生效。
        if ($r.error) {
            Write-EgressLog ("切换异常（等 guard 接管）: " + $r.error) $LogFile
            for ($i = 1; $i -le 15; $i++) {
                Start-Sleep -Seconds 10
                if ((Get-EgressStatus).routeMode -eq "phone") { break }
            }
        }
        $st = Get-EgressStatus
        $info = Get-PublicInfo

        Write-EgressLog ("批次 $Job 申请手机出口 -> 路由=$($st.routeMode) 网卡=$($st.phoneName) 出口=$($info.ip) $($info.isp)") $LogFile
        if ($r.error) { Write-EgressLog ("切换异常: " + $r.error) $LogFile }
        if (-not $info.ip) { Write-EgressLog "出口探测未取到公网 IP（不影响切换，仅缺记录）" $LogFile }
        if ($st.routeMode -eq "phone") { Write-TrafficBaseline -Job $Job }

        if (-not $st.phonePresent) {
            Write-EgressLog "!!! 未检测到手机网卡，本批将走办公出口（有被封风险）" $LogFile
            Send-EgressAlert "【舆情告警】采集批次未走手机出口（未检测到手机网卡）" @"
**批次 $Job 启动时未检测到手机网卡**

- 时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
- 当前出口: $($info.ip) / $($info.isp)
- 影响: 本批采集将使用办公网出口，可能触发 461/216 风控

请检查数据线是否插好、iPhone「个人热点」是否开启。
"@
        } elseif (Test-OfficeEgress $info $st.routeMode) {
            Write-EgressLog "!!! 已切手机但出口仍是办公 IP $($info.ip)，请检查手机热点" $LogFile
            Send-EgressAlert "【舆情告警】采集批次出口切手机失败" @"
**批次 $Job 已申请手机出口，但实测出口仍是办公网**

- 时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
- 实测出口: $($info.ip) / $($info.isp)
- 路由: v4[$($st.v4)] v6[$($st.v6)]

请检查 iPhone 个人热点是否允许 USB 共享。
"@
        }
    }
}

function Exit-CrawlerEgress {
    param([string]$Job, [string]$LogFile = "")
    Invoke-WithEgressLock {
        # 流量差分要在切回办公网之前做（切回后手机网卡计数器不再增长，但趁在位时读最稳）
        $traffic = Read-TrafficDelta
        if ($traffic) {
            Write-EgressLog ("批次 {0} 手机流量: 收 {1} MB / 发 {2} MB / 合计 {3} MB" -f `
                $Job, $traffic.receivedMB, $traffic.sentMB, [math]::Round($traffic.receivedMB + $traffic.sentMB, 1)) $LogFile
        }

        $lease = Read-EgressLease
        [void](Remove-StaleHolders $lease)
        if ($lease.holders.ContainsKey($Job)) { $lease.holders.Remove($Job) }

        if ($lease.holders.Count -eq 0 -and -not $lease.pin) {
            [void](Set-EgressMode -Mode "office")
            Start-Sleep -Seconds 2
            $st = Get-EgressStatus
            $info = Get-PublicInfo
            Write-EgressLog ("批次 $Job 结束 -> 出口归还办公网 (路由=$($st.routeMode) 出口=$($info.ip) $($info.isp))") $LogFile
        } else {
            $left = @($lease.holders.Keys) -join ","
            Write-EgressLog ("批次 $Job 结束，仍有持有者 [$left] -> 保持手机出口") $LogFile
        }
        Save-EgressLease $lease
    }
}

function Invoke-EgressReconcile {
    param([string]$LogFile = "")
    Invoke-WithEgressLock {
        $lease = Read-EgressLease
        $dropped = Remove-StaleHolders $lease
        if ($dropped.Count -gt 0) { Write-EgressLog ("回收僵尸持有者: " + ($dropped -join ",")) $LogFile }
        $st = Get-EgressStatus

        if ($lease.holders.Count -gt 0) {
            if ($st.routeMode -ne "phone") {
                [void](Set-EgressMode -Mode "phone")
                Write-EgressLog ("自愈: 有批次持有租约但默认路由不在手机 -> 已切回 (" + ((Get-EgressStatus).v4) + ")") $LogFile
            }
            if (-not $st.phonePresent) {
                Write-EgressLog "!!! 批次运行中但手机网卡已消失（数据线被拔？）" $LogFile
                Send-EgressAlert "【舆情告警】采集期间手机网卡掉线" @"
**检测到采集批次仍在运行，但手机网卡已消失**

- 时间: $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
- 持有租约的任务: $((@($lease.holders.Keys)) -join ", ")
- 当前默认路由: 见 logs/egress.log

若数据线被拔掉，本批后续请求将走办公 IP，有被风控风险。
"@
            }
        } elseif (-not $lease.pin) {
            if ($st.routeMode -eq "phone" -or $st.v6Leak) {
                [void](Set-EgressMode -Mode "office")
                Start-Sleep -Seconds 2
                $info = Get-PublicInfo
                $why = if ($st.routeMode -eq "phone") { "v4 在手机" } else { "v4 已在办公网但 v6 仍走手机" }
                Write-EgressLog ("无活动批次但出口仍在手机 -> 已回收办公网 [$why] (出口=$($info.ip) $($info.isp))") $LogFile
            }
        }
        Save-EgressLease $lease
    }
}
