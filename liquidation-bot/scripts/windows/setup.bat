@echo off
rem One-time setup: creates the Python environment the bot runs in.
cd /d "%~dp0\..\.."
py -3 -m venv .venv || python -m venv .venv
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt
echo.
echo Done. Start the bot with scripts\windows\run_bot.bat and the monitor with scripts\windows\run_monitor.bat
pause
