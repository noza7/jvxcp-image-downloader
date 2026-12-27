@echo off
chcp 65001 >nul
"C:\Users\Administrator\.workbuddy\binaries\python\envs\default\Scripts\python.exe" "%~dp0downloader.py" %*
if "%~1"=="" pause
