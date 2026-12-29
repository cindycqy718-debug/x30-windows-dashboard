@echo off
setlocal
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul
if not exist ".venv\Scripts\python.exe" goto setup
if not exist ".runtime" mkdir ".runtime"
set "TEMP=%CD%\.runtime"
set "TMP=%TEMP%"
set "PYTHONIOENCODING=utf-8"
set "PYTHONDONTWRITEBYTECODE=1"
if not exist "x30.local.json" goto setup
title X30 - Read status
".venv\Scripts\python.exe" -B -X utf8 guide_log.py --usb
set "result=%errorlevel%"
pause
exit /b %result%
:setup
echo Run Setup-X30.cmd first.
pause
exit /b 1
