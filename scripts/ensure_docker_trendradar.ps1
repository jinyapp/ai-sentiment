# ensure_docker_trendradar.ps1 - 确保 Docker 引擎在线 + TrendRadar 容器运行（2026-09-15 新增）
#
# 背景（P0）：TrendRadar 跑在 Docker 里，而 Docker Desktop 未设开机自启
#   （settings-store.json 里 AutoStart=false）。2026-09-09 机器重启后容器再未拉起，
#   TrendRadar 静默停摆 12 天（09-03 -> 09-15），07:00 晨报 + 21:00 热榜晚报全程未推；
#   因本项目自身邮件仍在正常发送，长期无人发现。
#   监控已补：pipeline/health_check.py::_trendradar_state（阈值 4h，2026-09-15）。
#   本脚本负责"自愈"：体检 -> 拉起 Docker Desktop -> 等待引擎 -> 确保容器 up -> 验证。
#
# 幂等，可重复跑，**无需管理员权限**。
#
# 用法：
#   powershell -ExecutionPolicy Bypass -File scripts\ensure_docker_trendradar.ps1
#       常规自愈：引擎没起就拉起 Docker Desktop，容器没跑就 up -d。
#   powershell -ExecutionPolicy Bypass -File scripts\ensure_docker_trendradar.ps1 -CheckOnly
#       只体检不改动；退出码 0=正常，1=异常（供其它脚本/任务调用）。
#   powershell -ExecutionPolicy Bypass -File scripts\ensure_docker_trendradar.ps1 -AtLogon
#       开机自启用（由 scripts\start_docker_trendradar.vbs 经 shell:startup 调用），
#       先等网络就绪再拉起，等待窗口放宽到 10 分钟。
#
# 日志：logs/ensure_docker.log（追加，仅保留末尾 500 行）

param(
    [switch]$CheckOnly,
    [switch]$AtLogon,
    [int]$WaitSeconds = 300
)

$ErrorActionPreference = 'Continue'

$root = Split-Path -Parent $PSScriptRoot
$composeDir = Join-Path $root 'vendor\TrendRadar\docker'
$logFile = Join-Path $root 'logs\ensure_docker.log'
$dockerDesktopExe = 'C:\Program Files\Docker\Docker\Docker Desktop.exe'

if ($AtLogon) { $WaitSeconds = 600 }

function Write-Log {
    param([string]$Msg)
    $line = ('[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Msg)
    Write-Host $line
    try {
        Add-Content -Path $logFile -Value $line -Encoding UTF8 -ErrorAction SilentlyContinue
    } catch { }
}

function Get-DockerExe {
    $c = Get-Command docker -ErrorAction SilentlyContinue
    if ($c) { return $c.Source }
    $p = 'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
    if (Test-Path $p) { return $p }
    return $null
}

function Test-DockerEngine {
    param([string]$DockerExe)
    $v = & $DockerExe info --format '{{.ServerVersion}}' 2>$null
    if ($LASTEXITCODE -eq 0 -and "$v" -match '^\d+\.\d+') { return "$v".Trim() }
    return $null
}

Write-Log ('=== ensure_docker_trendradar 启动 (CheckOnly={0}, AtLogon={1}) ===' -f $CheckOnly, $AtLogon)

# 日志裁剪：仅保留末尾 500 行，避免长期运行无限增长
try {
    if (Test-Path $logFile) {
        $all = @(Get-Content -Path $logFile -ErrorAction SilentlyContinue)
        if ($all.Count -gt 500) {
            [IO.File]::WriteAllLines($logFile, $all[($all.Count - 500)..($all.Count - 1)],
                                     (New-Object System.Text.UTF8Encoding $false))
        }
    }
} catch { }

# 开机自启：给网络/磁盘一点缓冲时间
if ($AtLogon) { Start-Sleep -Seconds 20 }

# ---------- 1. 定位 docker CLI ----------
$dockerExe = Get-DockerExe
if (-not $dockerExe) {
    Write-Log 'ERROR: 未找到 docker.exe（Docker Desktop 未安装？）'
    exit 1
}
Write-Log ('docker.exe: {0}' -f $dockerExe)

# ---------- 2. 引擎探活（不可达则拉起 Docker Desktop） ----------
$ver = Test-DockerEngine -DockerExe $dockerExe
if ($ver) {
    Write-Log ('Docker 引擎已就绪: {0}' -f $ver)
} else {
    Write-Log 'Docker 引擎不可达（dockerDesktopLinuxEngine 管道不存在）'
    if ($CheckOnly) {
        Write-Log 'CheckOnly 模式 -> 不启动，退出码 1'
        exit 1
    }
    $ddRunning = @(Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue).Count -gt 0
    if ($ddRunning) {
        Write-Log 'Docker Desktop 进程已在（引擎仍在初始化），继续等待'
    } elseif (Test-Path $dockerDesktopExe) {
        Write-Log ('启动 Docker Desktop: {0}' -f $dockerDesktopExe)
        try { Start-Process -FilePath $dockerDesktopExe | Out-Null } catch {
            Write-Log ('ERROR: 启动失败 - {0}' -f $_.Exception.Message)
            exit 1
        }
    } else {
        Write-Log ('ERROR: 找不到 {0}' -f $dockerDesktopExe)
        exit 1
    }

    $sw = [Diagnostics.Stopwatch]::StartNew()
    while ($sw.Elapsed.TotalSeconds -lt $WaitSeconds) {
        Start-Sleep -Seconds 5
        $ver = Test-DockerEngine -DockerExe $dockerExe
        if ($ver) { break }
    }
    if (-not $ver) {
        Write-Log ('ERROR: 等待 {0}s 后引擎仍不可达。可能原因：Docker Desktop 弹了授权框未点"是"，' -f $WaitSeconds)
        Write-Log '       或 WSL2/虚拟化未启用。请手动打开 Docker Desktop 确认后再跑本脚本。'
        exit 1
    }
    Write-Log ('Docker 引擎就绪: {0}（等待 {1:N0}s）' -f $ver, $sw.Elapsed.TotalSeconds)
}

# ---------- 3. 确保 trendradar 容器运行 ----------
if (-not (Test-Path $composeDir)) {
    Write-Log ('ERROR: compose 目录不存在: {0}' -f $composeDir)
    exit 1
}

Push-Location $composeDir
try {
    $status = (& $dockerExe ps --filter 'name=^trendradar$' --format '{{.Status}}' 2>$null | Out-String).Trim()
    if ($status) { Write-Log ('容器现状: {0}' -f $status) } else { Write-Log '容器现状: 未运行/不存在' }

    if (-not $CheckOnly) {
        # 幂等：配置无变化时 compose 不会重建（"Container trendradar Running"）
        # 注：docker compose 把进度写到 stderr，PowerShell 会把它包成 NativeCommandError 噪声，
        #     故经 cmd /c 合并 2>&1 后再交给 PowerShell（只看到纯文本）。
        Write-Log 'docker compose up -d trendradar ...'
        $out = & cmd.exe /c "`"$dockerExe`" compose up -d trendradar 2>&1"
        $code = $LASTEXITCODE
        foreach ($l in ($out -split "`r?`n")) {
            if ("$l".Trim()) { Write-Log ('  | ' + "$l".Trim()) }
        }
        if ($code -ne 0) {
            Write-Log ('ERROR: docker compose up 失败（exit={0}）' -f $code)
            Pop-Location
            exit 1
        }
        Start-Sleep -Seconds 8
    }

    $status = (& $dockerExe ps --filter 'name=^trendradar$' --format '{{.Status}}' 2>$null | Out-String).Trim()
    $up = $status -match '^Up'
    Write-Log ('容器最终状态: {0} -> {1}' -f $status, $(if ($up) { 'OK' } else { 'FAIL' }))
} finally {
    Pop-Location
}

# ---------- 4. 产物新鲜度（信息性，不判失败；告警由 health_check 负责） ----------
$dbDir = Join-Path $root 'vendor\TrendRadar\output\news'
$latest = Get-ChildItem -Path $dbDir -Filter '*.db' -ErrorAction SilentlyContinue |
          Sort-Object LastWriteTime | Select-Object -Last 1
if ($latest) {
    $ageH = [math]::Round(((Get-Date) - $latest.LastWriteTime).TotalHours, 1)
    Write-Log ('最近热榜 DB: {0}（{1}h 前）' -f $latest.Name, $ageH)
} else {
    Write-Log '最近热榜 DB: 无（容器首次运行需要几十秒才会写库）'
}

if ($up) {
    Write-Log '结果: 正常'
    exit 0
} else {
    Write-Log '结果: 异常（容器未处于 Up），请查 docker logs trendradar --tail 50'
    exit 1
}
