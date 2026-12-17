@echo off
setlocal DisableDelayedExpansion
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" -PauseSync
set "status=%errorlevel%"
pause
exit /b %status%
