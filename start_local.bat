@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if /i "%~1"=="--headless" (
    wscript.exe //B "%~dp0start_background.vbs"
    exit /b 0
)

set "PY_EXE="

REM 1. Prefer project .venv if already created (Home PC)
if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_EXE=%~dp0.venv\Scripts\python.exe"
    goto :found_py
)

REM 2. Otherwise detect system Python (py launcher or python in PATH) and create .venv automatically
where py >nul 2>nul
if %errorlevel%==0 (
    echo [首次啟動] 正在建立獨立虛擬環境 .venv 並安裝套件...
    py -3 -m venv "%~dp0.venv"
    if exist "%~dp0.venv\Scripts\python.exe" (
        "%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
        "%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
        set "PY_EXE=%~dp0.venv\Scripts\python.exe"
        goto :found_py
    )
)

where python >nul 2>nul
if %errorlevel%==0 (
    echo [首次啟動] 正在建立獨立虛擬環境 .venv 並安裝套件...
    python -m venv "%~dp0.venv"
    if exist "%~dp0.venv\Scripts\python.exe" (
        "%~dp0.venv\Scripts\python.exe" -m pip install --upgrade pip >nul 2>nul
        "%~dp0.venv\Scripts\python.exe" -m pip install -r "%~dp0requirements.txt"
        set "PY_EXE=%~dp0.venv\Scripts\python.exe"
        goto :found_py
    )
)

echo [錯誤] 找不到 Python！請先在電腦安裝 Python 3.12+（勾選 Add Python to PATH）後再試。
pause
exit /b 1

:found_py
set "APP_PORT=8080"
if exist "%~dp0.env" for /f "tokens=2 delims== " %%a in ('findstr /r /b /c:"PORT=[0-9]" "%~dp0.env"') do set "APP_PORT=%%a"
echo 使用 Python: "%PY_EXE%"
echo 啟動「台灣通｜大眾運輸與美食導航」於 http://127.0.0.1:%APP_PORT% ...

if exist "%~dp0logs\manual_stop.flag" del /f /q "%~dp0logs\manual_stop.flag" >nul 2>nul
if exist "%~dp0logs\stop.flag" del /f /q "%~dp0logs\stop.flag" >nul 2>nul

start "" "http://127.0.0.1:%APP_PORT%"

:run_loop
"%PY_EXE%" -u backend\app.py
echo.
echo [自動重啟] 偵測到程式結束（代碼 %errorlevel%），5 秒後自動重新啟動...（按 Ctrl+C 可停止）
timeout /t 5 /nobreak >nul
goto :run_loop
