@echo off
setlocal
pushd "%~dp0" || exit /b 1
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -File "%~dp0X30-WiFi.ps1"
set "result=%errorlevel%"
popd
echo.
pause
exit /b %result%
