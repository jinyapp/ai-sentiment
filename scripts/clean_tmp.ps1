# 临时目录清理（2026-12-08）
# 背景：各跑批脚本都把 TEMP 钉在项目 .tmp（计划任务会话没有可用临时目录），
# 进程被强杀/超时自杀后临时文件留下来，且 Python 侧从不回收；2026-12-08 实测
# 堆到 2825 个 / 907 MB，health_check 每半小时告警一次。
# 做法：只删 6 小时前的文件（正在跑的批次写的文件不动），jieba.cache 保留
# （删了每次冷启动都要重建 0.4 秒，且它本身不大）。空目录一并清掉。
#
# 用法：powershell -ExecutionPolicy Bypass -File scripts\clean_tmp.ps1 [-Hours 6] [-DryRun]
param([int]$Hours = 6, [switch]$DryRun)

$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$tmp  = Join-Path $root ".tmp"
$log  = Join-Path $root "logs\tmpclean.log"

function Write-Log($msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    $line | Out-File -Append -FilePath $log -Encoding utf8
}

if (-not (Test-Path $tmp)) { exit 0 }

$cutoff = (Get-Date).AddHours(-$Hours)
$all    = @(Get-ChildItem -LiteralPath $tmp -Recurse -File -ErrorAction SilentlyContinue)
$stale  = @($all | Where-Object { $_.LastWriteTime -lt $cutoff -and $_.Name -ne "jieba.cache" })
$sizeMb = [math]::Round((($stale | Measure-Object Length -Sum).Sum) / 1MB, 1)

if ($stale.Count -eq 0) {
    Write-Log "无需清理（共 $($all.Count) 个文件，$Hours 小时内无陈旧文件）"
    exit 0
}
if ($DryRun) {
    Write-Log "DryRun：将删除 $($stale.Count) 个 / $sizeMb MB（共 $($all.Count) 个）"
    exit 0
}

$ok = 0; $fail = 0
foreach ($f in $stale) {
    try { Remove-Item -LiteralPath $f.FullName -Force -ErrorAction Stop; $ok++ }
    catch { $fail++ }
}
# 清空目录（删文件后留下的空壳）
Get-ChildItem -LiteralPath $tmp -Recurse -Directory -ErrorAction SilentlyContinue |
    Sort-Object FullName -Descending |
    ForEach-Object {
        if (-not (Get-ChildItem -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue)) {
            Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue
        }
    }

$left = @(Get-ChildItem -LiteralPath $tmp -Recurse -File -ErrorAction SilentlyContinue)
$leftMb = [math]::Round((($left | Measure-Object Length -Sum).Sum) / 1MB, 1)
Write-Log "删除 $ok 个 / $sizeMb MB（失败 $fail），剩余 $($left.Count) 个 / $leftMb MB"

# 日志自身限长：超过 1MB 滚动一份
if ((Get-Item $log).Length -gt 1MB) { Move-Item -Force $log "$log.old" }
exit 0