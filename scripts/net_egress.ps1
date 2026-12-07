# net_egress.ps1 - 采集出口管理（手动工具，2026-10-19 v2）
#
# 用法:
#   .\scripts\net_egress.ps1 check       查看网卡 / 默认路由 / 真实出口 IP
#   .\scripts\net_egress.ps1 bind        手动把出口切到手机（并 pin 住，健康检查不会改回）
#   .\scripts\net_egress.ps1 office      手动把出口切回办公网（并解除 pin）
#   .\scripts\net_egress.ps1 reconcile   按租约文件自愈（健康检查每 30 分钟自动调用）
#
# 批次自动化：run_full_crawl.ps1 / run_inc_18.ps1（任务名仍为 ai-sentiment-inc-15，启动器指向
# run_inc_15.ps1 这个兼容壳，它会转交 run_inc_18.ps1）已内置「开始占出口、结束还出口」，
# 正常不需要手动 bind。手动 bind 用于临时补采/调试。
#
# 实现说明见 scripts\egress_lib.ps1 头部注释：
#   iPhone 网卡忽略 InterfaceMetric，必须用 Set-NetRoute 改路由 RouteMetric；
#   IPv4 与 IPv6 默认路由都要处理；取出口 IP 必须用独立 curl 进程（避免连接复用误判）。
#
# 需管理员权限（改路由）。

param(
    [Parameter(Position = 0)][string]$Action = "check"
)

$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

$lib = Join-Path $PSScriptRoot "egress_lib.ps1"
if (-not (Test-Path $lib)) { throw "missing $lib" }
. $lib

function Show-Status {
    $st = Get-EgressStatus
    $info = Get-PublicInfo
    Write-Host "=== 默认出口 ==="
    Write-Host ("  判定: " + $st.routeMode + "   (phone=手机热点 / office=办公网)")
    Write-Host ("  手机网卡: " + $(if ($st.phonePresent) { $st.phoneName } else { "未检测到" }))
    Write-Host ("  IPv4 默认路由: " + $st.v4)
    Write-Host ("  IPv6 默认路由: " + $st.v6)
    Write-Host ("  实测出口: " + $info.ip + "  " + $info.isp + "  " + $info.region)
    if (Test-OfficeEgress $info $st.routeMode) { Write-Host "  [!] 当前是办公网出口（爬虫在批次窗口内不应停在这里）" -ForegroundColor Yellow }
}

switch ($Action.ToLower()) {
    "check" { Show-Status }
    "bind" {
        $r = Set-EgressMode -Mode "phone"
        # pin 存在租约文件（.egress_lease.json）里，不是告警状态文件（.egress_state.json）。
        # 2026-12-07 修正：原实现读 Read-EgressState 再写 $st.pin，那个对象没有 pin 字段，
        # 直接抛 "The property 'pin' cannot be found"，手动切出口与恢复办公网全废。
        $lease = Read-EgressLease
        $lease.pin = "manual"
        Save-EgressLease $lease
        Start-Sleep -Seconds 2
        Show-Status
        if ($r.error) { Write-Host ("[!] " + $r.error) -ForegroundColor Yellow }
        Write-Host "已 pin 在手机出口；恢复办公网: .\scripts\net_egress.ps1 office"
    }
    "office" {
        [void](Set-EgressMode -Mode "office")
        $lease = Read-EgressLease
        $lease.pin = $null
        Save-EgressLease $lease
        Start-Sleep -Seconds 2
        Show-Status
        Write-Host "已切回办公网并解除 pin。"
    }
    "unbind" {
        [void](Set-EgressMode -Mode "office")
        $lease = Read-EgressLease
        $lease.pin = $null
        Save-EgressLease $lease
        Start-Sleep -Seconds 2
        Show-Status
    }
    "reconcile" {
        Invoke-EgressReconcile
        Show-Status
    }
    default { throw "unknown action: $Action (check|bind|office|unbind|reconcile)" }
}
