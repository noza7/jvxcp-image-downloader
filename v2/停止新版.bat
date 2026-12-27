@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist .port exit /b
set /p PORT=<.port
for /f %%P in ('powershell -NoProfile -Command "(Get-NetTCPConnection -State Listen -LocalPort %PORT% -ErrorAction SilentlyContinue).OwningProcess"') do taskkill /PID %%P /F >nul 2>&1
if exist .pid (
  set /p P=<.pid
  taskkill /PID %P% /F >nul 2>&1
  del .pid >nul 2>&1
)
del .port >nul 2>&1