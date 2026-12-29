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
title X30 - Offline tests
".venv\Scripts\python.exe" -B -X utf8 -m unittest discover
if errorlevel 1 goto failure
node.exe --version >nul 2>&1
if errorlevel 1 goto skipnode
node.exe --test test_control_ui.cjs
if errorlevel 1 goto failure
goto success
:skipnode
echo Node.js unavailable. Skipped web tests.
:success
echo Offline tests passed. No hardware required.
set "result=0"
goto done
:failure
echo Test failure. Read the error above.
set "result=1"
:done
pause
exit /b %result%
:setup
echo Run Setup-X30.cmd first.
pause
exit /b 1
