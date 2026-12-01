@echo off
rem Xiaohongshu QR login wizard (2026-11-17)
rem Double-click: opens CDP Chrome on xiaohongshu -> scan -> auto sync cookie + verify + clear cooldown
chcp 65001 >nul
setlocal
set "ROOT=E:\workspace\ai-sentiment"
set "TEMP=%ROOT%\.tmp"
set "TMP=%TEMP%"
if not exist "%TEMP%" mkdir "%TEMP%"
cd /d "%ROOT%"

echo ==================================================
echo  XiaoHongShu QR Login  ^(CDP Chrome^)
echo  Page pops up and comes to front automatically.
echo  After scanning: cookie is written back,
echo  verified, and risk cooldown is cleared.
echo ==================================================
echo.

".venv\Scripts\python.exe" "scripts\xhs_login.py" %*
set RC=%ERRORLEVEL%
echo.
if "%RC%"=="0" (
  echo [OK] cookie refreshed + verified. Next batch will use it.
) else if "%RC%"=="2" (
  echo [FAIL] logged in but server rejected. Check phone 4G egress / account, then rerun.
) else if "%RC%"=="3" (
  echo [WAIT] no login detected. Scan in Chrome, then rerun this shortcut.
) else (
  echo [ERR] exit code %RC%. See output above.
)
echo.
pause
