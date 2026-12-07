@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo 正在設定「台灣通｜大眾運輸與美食導航」開機自動啟動與當機守護程式...

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ProjectDir = (Get-Location).Path; $q = [char]34; $vbsPath = Join-Path $ProjectDir 'start_background.vbs'; $StartupDir = [Environment]::GetFolderPath('Startup'); $LegacyShortcut = Join-Path $StartupDir '雙北通背景自動啟動.lnk'; if (Test-Path -LiteralPath $LegacyShortcut) { Remove-Item -LiteralPath $LegacyShortcut -Force -ErrorAction SilentlyContinue }; $ShortcutPath = Join-Path $StartupDir '台灣通背景自動啟動.lnk'; $WshShell = New-Object -ComObject WScript.Shell; $Shortcut = $WshShell.CreateShortcut($ShortcutPath); $Shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\wscript.exe'; $Shortcut.Arguments = '//B ' + $q + $vbsPath + $q; $Shortcut.WorkingDirectory = $ProjectDir; $Shortcut.Description = '台灣通｜大眾運輸與美食導航（含當機自動重啟守護程式）'; $Shortcut.Save(); Write-Output ('[1/3] 已建立開機啟動捷徑: ' + $ShortcutPath)"

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$ProjectDir = (Get-Location).Path; $q = [char]34; $vbsPath = Join-Path $ProjectDir 'start_background.vbs'; try { $action = New-ScheduledTaskAction -Execute 'wscript.exe' -Argument ('//B ' + $q + $vbsPath + $q + ' --scheduled'); $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5); $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable; Register-ScheduledTask -TaskName 'TwTransitFoodWatchdog' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null; Write-Output '[2/3] 已註冊工作排程器每 5 分鐘自動巡檢任務: TwTransitFoodWatchdog' } catch { Write-Output ('[2/3] 警告：無法註冊工作排程器任務（不影響開機啟動捷徑與守護程式運作）：' + $_.Exception.Message) }"

if exist "%~dp0logs\manual_stop.flag" del /f /q "%~dp0logs\manual_stop.flag" >nul 2>nul
if exist "%~dp0logs\stop.flag" del /f /q "%~dp0logs\stop.flag" >nul 2>nul

wscript.exe //B "%~dp0start_background.vbs"
echo [3/3] 已在背景啟動守護程式（watchdog.ps1），若服務尚未啟動或發生當機將會自動拉起。

if /i not "%~1"=="--no-pause" pause
