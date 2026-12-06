@echo off
rem Serves the read-only monitor on http://127.0.0.1:8787 and restarts it if it stops.
rem To see it from your phone: tailscale serve --bg 8787   (never "tailscale funnel")
cd /d "%~dp0\..\.."
set CONFIG=config.arbitrum.toml
if exist config.toml set CONFIG=config.toml
title liqbot monitor
:loop
.venv\Scripts\python -m liqbot -c %CONFIG% monitor
timeout /t 10 /nobreak >nul
goto loop
