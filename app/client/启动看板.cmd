@echo off
setlocal
set "syncroot=%LOCALAPPDATA%\CodexUsageSync"
if not exist "%syncroot%\venv\Scripts\python.exe" (
    echo Install the device collector and pair this device first.
    pause
    exit /b 1
)
"%syncroot%\venv\Scripts\python.exe" -I "%syncroot%\updater.py" open
if errorlevel 1 (
    pause
    exit /b 1
)
