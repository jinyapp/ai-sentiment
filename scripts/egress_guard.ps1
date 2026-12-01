# egress_guard.ps1 - 出口守护（计划任务 ai-sentiment-egress-guard，每 5 分钟）
#
# 只做一件事：调 Invoke-EgressReconcile。典型场景：
#   ① 拔插数据线后手机网卡重新拿到 metric=0 的默认路由 → 5 分钟内把出口收回办公网；
#   ② 批次进程被强杀、finally 没跑 → 5 分钟内回收出口（健康检查那条是 30 分钟兜底）；
#   ③ 批次运行中掉回办公网（手机掉线又恢复）→ 切回手机。
#
# 无变更时不写日志、不发网络请求、不做任何写入 —— 办公网 + 无租约时直接退出。
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

. (Join-Path $PSScriptRoot "egress_lib.ps1")

$st = Get-EgressStatus
$lease = Read-EgressLease

# 稳态：出口在办公网、没有批次持有租约、也没有手动 pin → 无事可做
# 注意必须同时检查 v6Leak：办公网没有 IPv6 默认路由，手机那条是唯一候选，
# v4 已在办公网时若 v6 仍是 256，双栈站点（微博等）照样从手机出去。
if ($st.routeMode -eq "office" -and -not $st.v6Leak -and $lease.holders.Count -eq 0 -and -not $lease.pin) { exit 0 }

Invoke-EgressReconcile
exit 0
