@echo off
setlocal
cd /d "%~dp0"
title Feedback Telegram Bot

if not exist "requirements.txt" (
    echo ERROR: requirements.txt is missing.
    echo Extract the complete project archive, not an update patch.
    pause
    exit /b 1
)
if not exist "bot.py" (
    echo ERROR: bot.py is missing. The project archive is incomplete.
    pause
    exit /b 1
)
if not exist ".env" (
    echo ERROR: Local configuration file is missing.
    echo Restore your existing local configuration file before starting the bot.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating Python virtual environment...
    where py >nul 2>nul
    if errorlevel 1 (
        echo ERROR: Python Launcher 'py' was not found.
        echo Install Python 3.11 or newer and enable the Python Launcher option.
        pause
        exit /b 1
    )
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" >nul 2>&1
    if errorlevel 1 (
        echo ERROR: Python 3.11 or newer is required.
        pause
        exit /b 1
    )
    py -3 -m venv .venv
    if errorlevel 1 (
        echo ERROR: Could not create the virtual environment.
        pause
        exit /b 1
    )
) else (
    echo [1/4] Virtual environment found.
)

".venv\Scripts\python.exe" -c "import aiogram, aiosqlite, dotenv" >nul 2>&1
if errorlevel 1 (
    echo [2/4] Installing project dependencies...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
    if errorlevel 1 (
        echo ERROR: Dependency installation failed.
        echo Check your internet connection and try again.
        pause
        exit /b 1
    )
) else (
    echo [2/4] Dependencies already installed.
)

echo [3/4] Local configuration file found.

echo [4/4] Starting Feedback Telegram Bot...
".venv\Scripts\python.exe" bot.py
set BOT_EXIT_CODE=%ERRORLEVEL%
if not "%BOT_EXIT_CODE%"=="0" (
    echo.
    echo The bot stopped with exit code %BOT_EXIT_CODE%.
    pause
)
endlocal & exit /b %BOT_EXIT_CODE%
