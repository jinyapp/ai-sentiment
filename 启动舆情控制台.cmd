@echo off
chcp 65001 >nul
title Taiyuan Sentiment Console - Start
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_ai_sentiment.ps1"
echo.
echo Startup check finished. Open the URL printed above in your browser.
echo You can close this window; the background console keeps running.
pause
