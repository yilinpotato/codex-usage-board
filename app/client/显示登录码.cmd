@echo off
setlocal
chcp 65001 >nul
title Codex 看板登录码
set "syncroot=%LOCALAPPDATA%\CodexUsageSync"
if not exist "%syncroot%\venv\Scripts\python.exe" (
    echo Install the device collector and pair this device first.
    pause
    exit /b 1
)
"%syncroot%\venv\Scripts\python.exe" -I "%syncroot%\updater.py" login-code
set "status=%errorlevel%"
pause
exit /b %status%
