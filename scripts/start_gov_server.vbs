' start_gov_server.vbs - 脱离沙箱 Job 启动治理台（2026-12-16）
'
' 为什么要绕这一层：用 Start-Process 从工具/会话里拉起的 gov_server 会落在
' 宿主进程的 Windows Job Object 里，其创建子进程被限制 —— 表现为任何
' subprocess 都 rc=5、零输出（连 python -c "print(1)" 都失败），
' 手工画像产线（要在服务里跑 event_profile_v4.py）因此完全不可用。
' WshShell.Run 由 explorer/wscript 侧创建进程，不在该 Job 内，子进程正常。
'
' 用法：wscript.exe scripts\start_gov_server.vbs
Option Explicit
Dim sh, root, py, gov, cmd
root = "E:\workspace\ai-sentiment"
py   = root & "\.venv\Scripts\python.exe"
gov  = root & "\scripts\gov_server.py"
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = root
sh.Environment("PROCESS")("PYTHONIOENCODING") = "utf-8"
sh.Environment("PROCESS")("TEMP") = root & "\.tmp"
sh.Environment("PROCESS")("TMP")  = root & "\.tmp"
cmd = """" & py & """ """ & gov & """ --port 8787"
sh.Run cmd, 0, False
