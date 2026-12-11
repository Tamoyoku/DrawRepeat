@echo off
cd /d "%~dp0"

set "PY="
if exist "%USERPROFILE%\MiniConda3\python.exe" set "PY=%USERPROFILE%\MiniConda3\python.exe"
if not defined PY where py >nul 2>nul && set "PY=py"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
    echo Python not found. Install Python 3.10+ from https://www.python.org/downloads/
    echo Tick "Add python.exe to PATH" during installation.
    pause
    exit /b 1
)

"%PY%" -c "import telethon, aiohttp, PIL" 2>nul
if errorlevel 1 (
    echo Installing libraries, please wait...
    "%PY%" -m pip install -r requirements.txt
)

echo Starting web Telegram at http://127.0.0.1:8765
echo Close this window to stop the server.
"%PY%" "%~dp0web_telegram.py"
pause
