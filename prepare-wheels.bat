@echo off
setlocal
call "%~dp0build.bat" -PrepareWheels %*
exit /b %ERRORLEVEL%
