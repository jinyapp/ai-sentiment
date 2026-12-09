@echo off
chcp 65001 >nul
title 太原舆情 · 启动
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\start_ai_sentiment.ps1"
if errorlevel 1 pause