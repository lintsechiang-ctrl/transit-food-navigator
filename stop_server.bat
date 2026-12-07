@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist "%~dp0logs" mkdir "%~dp0logs"
echo stopped>"%~dp0logs\manual_stop.flag"
echo stopped>"%~dp0logs\stop.flag"

echo 正在停止「台灣通｜大眾運輸與美食導航」背景服務與守護程式...

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$logDir = Join-Path (Get-Location).Path 'logs'; function Stop-Tree([int]$rpid) { Get-CimInstance Win32_Process -Filter ('ParentProcessId = ' + $rpid) -ErrorAction SilentlyContinue | ForEach-Object { if ($_.ProcessId) { Stop-Tree ([int]$_.ProcessId) } }; Stop-Process -Id $rpid -Force -ErrorAction SilentlyContinue }; $targets = @(@{File='watchdog.pid'; Pattern='powershell*'}, @{File='server.pid'; Pattern='python*'}); foreach ($t in $targets) { $pFile = Join-Path $logDir $t.File; if (Test-Path -LiteralPath $pFile) { $pidText = (Get-Content -LiteralPath $pFile -ErrorAction SilentlyContinue | Select-Object -First 1); if ($pidText -and ($pidText.Trim() -match '^\d+$')) { $targetPid = [int]$pidText.Trim(); $proc = Get-Process -Id $targetPid -ErrorAction SilentlyContinue; if ($proc -and ($proc.ProcessName -like $t.Pattern)) { Write-Output ('Stopping ' + $proc.ProcessName + ' (PID=' + $targetPid + ')...'); Stop-Process -Id $targetPid -ErrorAction SilentlyContinue; $waited = 0; while ($waited -lt 20) { Start-Sleep -Milliseconds 100; $waited++; if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { break } }; Stop-Tree $targetPid } } Remove-Item -LiteralPath $pFile -Force -ErrorAction SilentlyContinue } }"

if exist "%~dp0logs\stop.flag" del /f /q "%~dp0logs\stop.flag" >nul 2>nul

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$port = 8080; $envFile = Join-Path (Get-Location).Path '.env'; if (Test-Path -LiteralPath $envFile) { $m = Select-String -LiteralPath $envFile -Pattern '^\s*PORT\s*=\s*(\d+)' | Select-Object -First 1; if ($m) { $port = [int]$m.Matches[0].Groups[1].Value } }; $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue; if ($conn) { Write-Output ('[提示] 偵測到仍有外部或系統管理員視窗開啟的 Python 程式正在監聽 Port ' + $port + '，請手動關閉該視窗。') } else { Write-Output ('[完成] Port ' + $port + ' 已無監聽程式，背景服務已完全停止。') }"

if /i not "%~1"=="--no-pause" pause
