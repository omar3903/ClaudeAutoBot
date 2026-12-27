@echo off
rem Opens IB Gateway, logs it in to your paper account and runs AutoTradeBot in this window.
rem Double-click it, or put a shortcut to it on the desktop - or in the Startup folder
rem (Win+R, shell:startup) to have it all start with Windows.
title AutoTradeBot - to stop it, press Quit on its page: don't close this window
cd /d "%~dp0.."
".venv\Scripts\python.exe" scripts\start.py %*
echo.
pause
