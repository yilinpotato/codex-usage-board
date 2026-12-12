@echo off
setlocal
set "syncroot=%LOCALAPPDATA%\CodexUsageSync"
if not exist "%syncroot%\venv\Scripts\python.exe" (
    echo Please install the dashboard collector on this device first.
    pause
    exit /b 1
)
"%syncroot%\venv\Scripts\python.exe" -I "%syncroot%\updater.py" approve
if errorlevel 1 (
    pause
    exit /b 1
)
