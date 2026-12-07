@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo 正在移除「台灣通｜大眾運輸與美食導航」自動啟動設定...

powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$StartupDir = [Environment]::GetFolderPath('Startup'); $removed = $false; foreach ($name in @('台灣通背景自動啟動.lnk', '雙北通背景自動啟動.lnk')) { $ShortcutPath = Join-Path $StartupDir $name; if (Test-Path -LiteralPath $ShortcutPath) { Remove-Item -LiteralPath $ShortcutPath -Force; Write-Output ('[1/3] 已刪除開機啟動捷徑: ' + $ShortcutPath); $removed = $true } }; if (-not $removed) { Write-Output '[1/3] 開機啟動捷徑不存在，略過。' }"

schtasks /Delete /F /TN "TwTransitFoodWatchdog" >nul 2>nul
if %errorlevel%==0 (
    echo [2/3] 已移除工作排程器任務: TwTransitFoodWatchdog
) else (
    echo [2/3] 工作排程器任務不存在或無須移除，略過。
)

echo [3/3] 正在停止背景服務與守護程式...
call "%~dp0stop_server.bat" --no-pause

if /i not "%~1"=="--no-pause" pause
