@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .pid exit
set /p PID=<.pid
taskkill /PID %PID% /F >nul 2>&1
del .pid >nul 2>&1
