@echo off
rem One-click cloud deploy (Cloud Run backend + Firebase Hosting frontend). See tools\deploy_cloud.ps1
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\deploy_cloud.ps1" %*
echo.
pause
