# 太原舆情系统 - CDP 专用真实 Chrome 保活脚本（方案 B，运维笔记 #48，2026-08-31）
# 功能：确保「专用 profile 的真实 Chrome」带 --remote-debugging-port 常开。
#   - 若 CDP 端口已在监听 → 什么都不做（已存活），退出 0
#   - 若不在 → 启动 Chrome（专用 profile + remote-debugging），等端口就绪，验证后退出
# 由计划任务 ai-sentiment-chrome-cdp 定时调用（登录时 + 每 15 分钟保活）。
# 注意：Chrome 136+ 拒绝「默认 user-data-dir」开远程调试，必须用专用 profile_dir（见 config/cdp.yaml）。
#
# 用法：powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ensure_chrome_cdp.ps1
#       powershell ... -File scripts\ensure_chrome_cdp.ps1 -OpenLoginPages   # 需要重新登录时
#
# 2026-10-22 修订：启动参数里原本硬编码了三平台首页（小红书/微博/抖音），本脚本每 15 分钟
# 保活一次、Chrome 一旦重启就会把三个首页重新弹出来——xhs 已停采（config/platforms.yaml），
# 用户却仍看到小红书窗口天天弹出。现改为：默认只开 about:blank，登录页改为显式开关。

param([switch]$OpenLoginPages)

$ErrorActionPreference = "Continue"
$root = "E:\workspace\ai-sentiment"
$logFile = Join-Path $root "logs\chrome_cdp.log"
New-Item -ItemType Directory -Force -Path (Split-Path $logFile) | Out-Null

$port = 9222
$profile = "E:\workspace\ai-sentiment\browser_data\cdp_chrome_profile"
$chromeCandidates = @(
    "C:\Users\Administrator\AppData\Local\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe",
    "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe"
)
$chrome = $null
foreach ($c in $chromeCandidates) {
    if (Test-Path $c) { $chrome = $c; break }
}
if (-not $chrome) {
    "=== $((Get-Date).ToString('yyyy-MM-dd HH:mm:ss')) FAIL: 未找到 Chrome/Edge ===" | Out-File -Append -FilePath $logFile -Encoding utf8
    exit 1
}

function Test-CdpPort([int]$p, [int]$timeoutMs = 3000) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", $p, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne($timeoutMs)) { $client.Close(); return $false }
        $connected = $client.Connected
        $client.Close()
        return $connected
    } catch { return $false }
}

# 已在监听 → 保活成功，什么都不做
if (Test-CdpPort $port) {
    exit 0
}

# 启动专用 Chrome
New-Item -ItemType Directory -Force -Path $profile | Out-Null
$chromeArgs = @(
    "--remote-debugging-port=$port",
    "--remote-debugging-address=127.0.0.1",
    "--user-data-dir=$profile",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
    "--disable-sync",
    "--disable-blink-features=AutomationControlled",
    "--exclude-switches=enable-automation",
    "--hide-crash-restore-bubble"
)
# 启动页（2026-10-22）：默认 about:blank，不再自动打开任何平台首页。
# 需要「在小号里重新登录某个平台」时，手动带 -OpenLoginPages 跑一次即可；
# 登录态存在专用 profile 里，长期有效，不需要每次重启 Chrome 都开这些页面。
if ($OpenLoginPages) {
    $chromeArgs += @("https://www.xiaohongshu.com", "https://weibo.com", "https://www.douyin.com")
} else {
    $chromeArgs += "about:blank"
}
"=== $((Get-Date).ToString('yyyy-MM-dd HH:mm:ss')) 启动 CDP Chrome ($chrome) port=$port ===" | Out-File -Append -FilePath $logFile -Encoding utf8

# 若已有同一 profile 的 Chrome 在跑（无 CDP 参数），先让它退出，避免 profile 锁冲突
$existing = Get-Process -Name chrome -ErrorAction SilentlyContinue | Where-Object {
    try { $_.StartInfo -ne $null } catch { $false }
}
# StartInfo 无法直接读命令行，改用 CIM 查 profile 路径
$sameProfile = Get-CimInstance Win32_Process -Filter "Name = 'chrome.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*$profile*" }
foreach ($proc in $sameProfile) {
    "  已有同 profile Chrome (pid=$($proc.ProcessId))，先结束避免锁冲突" | Out-File -Append -FilePath $logFile -Encoding utf8
    Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

Start-Process -FilePath $chrome -ArgumentList $chromeArgs | Out-Null

# 等待端口就绪（最长 30s）
$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    if (Test-CdpPort $port) { $ok = $true; break }
}
if ($ok) {
    "  CDP 端口 $port 就绪 OK" | Out-File -Append -FilePath $logFile -Encoding utf8
    exit 0
} else {
    "  FAIL: 端口 $port 未就绪" | Out-File -Append -FilePath $logFile -Encoding utf8
    exit 1
}
