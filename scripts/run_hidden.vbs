' run_hidden.vbs - hide-window launcher for scheduled tasks (2026-09-15).
' Usage: wscript.exe run_hidden.vbs "<script.ps1>" ["<arg1>" ...]
' Launches powershell.exe with a fully hidden window (WshShell.Run style 0),
' fire-and-forget: this vbs exits immediately, the powershell keeps running.
' Overlap protection relies on app-level locks (.crawl.lock / .analyze.lock).
Option Explicit
Dim sh, ps1, extra, i, cmd
If WScript.Arguments.Count = 0 Then WScript.Quit 1
Set sh = CreateObject("WScript.Shell")
ps1 = WScript.Arguments(0)
extra = ""
For i = 1 To WScript.Arguments.Count - 1
    extra = extra & " """ & WScript.Arguments(i) & """"
Next
cmd = "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & ps1 & """" & extra
sh.Run cmd, 0, False
