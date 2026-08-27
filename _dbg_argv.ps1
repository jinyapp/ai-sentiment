# Replicates run_daily.ps1 lines 22-23 exactly (UTF-8 no BOM, like the real file)
$root = "E:\workspace\ai-sentiment"
$py   = Join-Path $root ".venv\Scripts\python.exe"
$ws = (Get-Date).AddDays(-1).ToString("yyyy-MM-dd HH:mm:ss")
Write-Output ("PS51-TEST ws=[$ws]")
& $py -c "import sys; print('ARGV-TEST', sys.argv[1:])" --limit 300 --window-start $ws
