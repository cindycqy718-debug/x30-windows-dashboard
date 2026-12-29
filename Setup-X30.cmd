@echo off
setlocal
cd /d "%~dp0" || exit /b 1
chcp 65001 >nul
if not exist ".runtime" mkdir ".runtime"
set "TEMP=%CD%\.runtime"
set "TMP=%TEMP%"
set "PYTHONDONTWRITEBYTECODE=1"
where py.exe >nul 2>nul
if errorlevel 1 goto usepython
py -3 -B -X utf8 setup_x30.py
goto finish
:usepython
python.exe -B -X utf8 setup_x30.py
:finish
set "result=%errorlevel%"
if not "%result%"=="0" echo Setup failed. Check Python 3.10+ x64 and the network.
pause
exit /b %result%
