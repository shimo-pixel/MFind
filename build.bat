@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 exit /b 1
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File ".\build.ps1" %*
set "FIND_EXIT=%ERRORLEVEL%"
if not "%FIND_EXIT%"=="0" echo MFind setup did not complete. See the message above.
popd
exit /b %FIND_EXIT%
