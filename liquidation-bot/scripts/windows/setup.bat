@echo off
rem One-time setup: creates the Python environment the bot runs in.
rem Prefers Python 3.13 / 3.12 / 3.11: the newest Python may not have the crypto libraries yet.
rem An environment left on a newer Python is rebuilt when one of those is installed.
cd /d "%~dp0\..\.."
set REBUILD=
if exist .venv\Scripts\python.exe (
  .venv\Scripts\python -c "import sys" >nul 2>&1 || set REBUILD=1
  .venv\Scripts\python -c "import sys; sys.exit(sys.version_info[:2] > (3, 13))" >nul 2>&1 || (
    (py -3.13 -c "" || py -3.12 -c "" || py -3.11 -c "") >nul 2>&1 && set REBUILD=1
  )
) else (
  if exist .venv set REBUILD=1
)
if defined REBUILD (
  rmdir /s /q .venv 2>nul
  if exist .venv goto locked
)
if not exist .venv\Scripts\python.exe (
  py -3.13 -m venv .venv 2>nul || py -3.12 -m venv .venv 2>nul || py -3.11 -m venv .venv 2>nul || py -3 -m venv .venv || python -m venv .venv
)
if not exist .venv\Scripts\python.exe goto failed
.venv\Scripts\python --version
.venv\Scripts\python -m pip install --upgrade pip
.venv\Scripts\python -m pip install -r requirements.txt || (echo. & echo Installing the libraries failed, see above. & pause & exit /b 1)
echo.
echo Done. Start the bot with scripts\windows\run_bot.bat and the monitor with scripts\windows\run_monitor.bat
pause
exit /b 0

:locked
echo.
echo The old Python environment in %CD%\.venv is in use and could not be replaced.
echo Close every bot / monitor window (a running bot locks the folder), then run setup.bat again.
pause
exit /b 1

:failed
echo.
echo Could not create the Python environment in %CD%\.venv
echo Close every bot / monitor window (a running bot locks the folder), then run setup.bat again.
echo If it still fails, your antivirus may be blocking it: allow this folder and retry.
pause
exit /b 1
