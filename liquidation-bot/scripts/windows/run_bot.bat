@echo off
rem Runs the bot forever: if it stops for any reason it restarts after 10 seconds.
rem Live mode only: set LIQBOT_PRIVATE_KEY in this window first, never in a file in the repo.
cd /d "%~dp0\..\.."
set CONFIG=config.arbitrum.toml
if exist config.toml set CONFIG=config.toml
title liqbot - %CONFIG%
:loop
.venv\Scripts\python -m liqbot -c %CONFIG% run
echo %date% %time% bot stopped, restarting in 10 s
timeout /t 10 /nobreak >nul
goto loop
