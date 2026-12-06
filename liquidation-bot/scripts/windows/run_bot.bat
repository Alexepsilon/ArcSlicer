@echo off
rem Runs the bot forever: if it stops for any reason it restarts after 10 seconds.
rem   run_bot.bat            the Aave liquidation bot
rem   run_bot.bat compound   the Compound v3 engine
rem Live mode only: set LIQBOT_PRIVATE_KEY in this window first, never in a file in the repo.
cd /d "%~dp0\..\.."
set CONFIG=config.arbitrum.toml
if exist config.toml set CONFIG=config.toml
set CMD=%1
if "%CMD%"=="" set CMD=run
title liqbot %CMD% - %CONFIG%
:loop
.venv\Scripts\python -m liqbot -c %CONFIG% %CMD%
echo %date% %time% %CMD% stopped, restarting in 10 s
timeout /t 10 /nobreak >nul
goto loop
