@echo off
rem Starts the bot, the Compound engine and the monitor (minimised) every time you log in to Windows.
set STARTUP=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup
(
echo @echo off
echo start "liqbot" /min "%~dp0run_bot.bat"
echo start "liqbot compound" /min "%~dp0run_bot.bat" compound
echo start "liqbot monitor" /min "%~dp0run_monitor.bat"
) > "%STARTUP%\liqbot.bat"
echo Installed: %STARTUP%\liqbot.bat
echo Also set Windows to never sleep while plugged in (Settings, System, Power), or the bot pauses.
pause
