# 太原舆情系统 · 一键启动（2026-12-09）
#
# 干什么：按依赖顺序把「模型 → 采集浏览器 → 分流代理 → 控制台」拉齐，然后开浏览器。
#   ① 本地模型：8000（llama.cpp 27B）/ 8081（Strata 125B）都不通时，自动切到 llama 栈并等就绪；
#      已有一个在跑就直接用（config/llm.yaml 的 active=auto 会自动探到它）。
#   ② CDP Chrome：9222 没起就调 scripts\ensure_chrome_cdp.ps1（幂等，起了就退出 0）。
#   ③ 手机分流代理：7891，调 scripts\net_split.ps1 ensure（手机网卡不在就直连，不阻塞）。
#   ④ 控制台：8787 已在跑时询问是否重启（确认后结束旧进程再拉起），没在跑就直接起，然后开浏览器。
#
# 用法：双击根目录「启动舆情控制台.cmd」，或
#       powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_ai_sentiment.ps1
#       ... -NoBrowser     只拉起服务不开浏览器
#       ... -NoModel       跳过模型启动（只想看历史数据/治理事件时）
#       ... -Restart       8787 在跑时强制重启，不询问（无人值守/自动化用）
#       ... -KeepRunning   8787 在跑时保持现状，不询问
#       双击 .cmd 不带参数 → 8787 在跑时交互询问 Y/N；非交互环境默认保持现状，不卡在 Read-Host。
param(
    [switch]$NoBrowser,
    [switch]$NoModel,
    [switch]$Restart,
    [switch]$KeepRunning
)

$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$py = Join-Path $root ".venv\Scripts\python.exe"
$port = 8787
$logDir = Join-Path $root "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$env:TEMP = Join-Path $root ".tmp"
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Force -Path $env:TEMP | Out-Null

function Say($msg) { Write-Host $msg }
function Test-Port([int]$p, [int]$timeoutMs = 1200) {
    try {
        $c = New-Object System.Net.Sockets.TcpClient
        $iar = $c.BeginConnect("127.0.0.1", $p, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($timeoutMs)) { $c.Close(); return $false }
        $ok = $c.Connected; $c.Close(); return $ok
    } catch { return $false }
}
function Test-Model([int]$p) {
    try {
        $r = Invoke-WebRequest "http://127.0.0.1:$p/v1/models" -UseBasicParsing -TimeoutSec 2
        return $r.StatusCode -eq 200
    } catch { return $false }
}

Say "══ 太原舆情 · 启动检查 ══"

# ① 模型
if (-not $NoModel) {
    if (Test-Model 8000) {
        Say "[1/4] 本地模型：llama.cpp 8000 已就绪"
    } elseif (Test-Model 8081) {
        Say "[1/4] 本地模型：Strata 8081 在跑 → 舆情将直接使用 Strata 的模型（auto 探测）"
    } else {
        $sw = "D:\ai-tools\switch-local-stack.ps1"
        if (Test-Path $sw) {
            Say "[1/4] 本地模型：两栈都没起，正在切到 llama 栈（冷启动可能要 1~2 分钟）…"
            Start-Process -FilePath "powershell.exe" `
                -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $sw, "-To", "llama" `
                -WindowStyle Hidden | Out-Null
            $ok = $false
            for ($i = 0; $i -lt 60; $i++) {
                Start-Sleep -Seconds 3
                if ((Test-Model 8000) -or (Test-Model 8081)) { $ok = $true; break }
            }
            if ($ok) { Say "      模型已就绪" } else { Say "      模型 3 分钟内没起来 —— 采集/分析会失败，其余页面仍可用" }
        } else {
            Say "[1/4] 本地模型：未启动，且找不到 $sw（用桌面「Local stack status.cmd」手动起）"
        }
    }
} else {
    Say "[1/4] 本地模型：按参数跳过"
}

# ② CDP Chrome
if (Test-Port 9222) {
    Say "[2/4] CDP Chrome：9222 已在监听"
} else {
    Say "[2/4] CDP Chrome：未启动，正在拉起（专用 profile，不影响你自己用的浏览器）…"
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "scripts\ensure_chrome_cdp.ps1") | Out-Null
    if (Test-Port 9222) { Say "      9222 就绪" } else { Say "      9222 未就绪 —— xhs/微博/抖音的 CDP 采集会跳过" }
}

# ③ 手机分流代理（失败不阻塞：手机热点没开时就是直连）
try {
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $root "scripts\net_split.ps1") ensure 2>&1 | Out-Null
} catch { }
if (Test-Port 7891) {
    Say "[3/4] 分流代理：7891 就绪（xhs 与兜底槽位走手机流量）"
} else {
    Say "[3/4] 分流代理：7891 未起（手机热点没连？）→ 手机相关槽位自动退回直连"
}

# ④ 控制台（2026-12-16 交互重启）：先探测；在跑就问是否重启，确认后结束旧进程再拉起。
$govScript = Join-Path $root "scripts\gov_server.py"
$startIt = $false
if (-not (Test-Port $port)) {
    $startIt = $true
} else {
    Say "[4/4] 控制台：$port 已在运行"
    # 精确匹配本项目的 gov_server.py --port $port，避免误杀同机其它 python 进程
    $old = @(Get-CimInstance Win32_Process | Where-Object {
        $_.CommandLine -and $_.CommandLine -match "gov_server\.py" -and $_.CommandLine -match "--port\s+$port"
    })
    $tag = if ($old.Count) { "（PID " + ($old.ProcessId -join ",") + "）" } else { "" }

    $answer = ""
    if ($Restart) { $answer = "y" }
    elseif ($KeepRunning) { $answer = "n" }
    elseif ([Environment]::UserInteractive) {
        # 只有双击 .cmd 才有真控制台可问；无人值守/计划任务里不卡在 Read-Host
        try { $answer = Read-Host "      是否重启以加载最新代码？$tag [y/N]" }
        catch { $answer = "" }
    } else {
        Say "      非交互环境：保持现有服务不重启（要重启请显式加 -Restart）"
        $answer = "n"
    }

    if ($answer -match '^[yY]') {
        foreach ($p in $old) {
            # Stop-Process 在本机对部分进程会被拒，优先 .Kill()
            try { (Get-Process -Id $p.ProcessId -ErrorAction Stop).Kill() }
            catch { Stop-Process -Id $p.ProcessId -Force -Confirm:$false -ErrorAction SilentlyContinue }
        }
        Start-Sleep -Milliseconds 700
        if (Test-Port $port) {
            Say "      旧服务未退出，$port 仍被占用，本次不重复拉起"
        } else {
            Say "      旧服务已结束，正在重启…"
            $startIt = $true
        }
    } else {
        Say "      保持现有控制台运行（代码改动需重启才生效）"
    }
}
if ($startIt) {
    Say "[4/4] 控制台：正在启动 $port …"
    # Windows 环境变量不区分大小写，但 Start-Process 会收到大小写重复的代理键并报错
    foreach ($name in @("http_proxy", "https_proxy", "all_proxy", "no_proxy")) {
        $upper = $name.ToUpperInvariant()
        if ([Environment]::GetEnvironmentVariable($upper, "Process") -and
            [Environment]::GetEnvironmentVariable($name, "Process")) {
            [Environment]::SetEnvironmentVariable($name, $null, "Process")
        }
    }
    Start-Process -FilePath $py `
        -ArgumentList $govScript, "--port", "$port" `
        -WorkingDirectory $root -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logDir "gov_server.out") `
        -RedirectStandardError (Join-Path $logDir "gov_server.err") | Out-Null
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-Port $port) { break }
    }
    if (Test-Port $port) { Say "      $port 就绪" } else { Say "      $port 启动失败，看 logs\gov_server.err" }
}

$url = "http://127.0.0.1:$port/"
Say ""
Say "  日报大屏 → ${url}index.html"
Say "  事件治理 → ${url}gov.html"
Say "  采集运行 → ${url}crawl.html"
Say "  流量出口 → ${url}traffic.html"
Say "  词表看板 → ${url}words.html"
Say "  （停控制台：关闭对应 python 进程，或 scripts\net_split.ps1 stop 只停代理）"
Say ""

if (-not $NoBrowser) { Start-Process $url | Out-Null }
