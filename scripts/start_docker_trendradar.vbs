' start_docker_trendradar.vbs - logon autostart: ensure Docker engine + TrendRadar container (2026-09-15)
'
' Why: Docker Desktop has AutoStart=false, so after the 2026-09-09 reboot the TrendRadar
'      container never came back and stayed silently down for 12 days (no 07:00 / 21:00
'      hot-list push). This file lives in shell:startup and, at logon, launches
'      scripts\ensure_docker_trendradar.ps1 -AtLogon with a hidden window.
'
' Install (no admin needed):
'   copy scripts\start_docker_trendradar.vbs "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\"
' Uninstall: delete start_docker_trendradar.vbs from the Startup folder.
'
' Manual test: wscript.exe scripts\start_docker_trendradar.vbs
' Log: E:\workspace\ai-sentiment\logs\ensure_docker.log
Option Explicit
Dim sh, fso, ps1
Set sh = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
ps1 = "E:\workspace\ai-sentiment\scripts\ensure_docker_trendradar.ps1"
If Not fso.FileExists(ps1) Then WScript.Quit 2
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & ps1 & """ -AtLogon", 0, False
