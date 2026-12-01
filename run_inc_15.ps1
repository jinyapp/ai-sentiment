# run_inc_15.ps1 - 兼容壳（历史任务名残留，当前无计划任务引用）
#
# 增量批的正式入口是 run_inc_18.ps1，计划任务 `ai-sentiment-inc-18` 的动作直接指向它。
# 本文件仅为手工调用或旧启动器兼容保留，作用 = 转交 run_inc_18.ps1 执行。
#
# 真正的批次逻辑、出口租约都在 run_inc_18.ps1 —— 改逻辑请改那个文件。

$target = Join-Path (Split-Path -Parent $MyInvocation.MyCommand.Path) "run_inc_18.ps1"
if (-not (Test-Path $target)) { throw "missing $target" }
& $target
exit $LASTEXITCODE
