@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 exit /b 1
echo Building MFind for Windows x64 with Python 3.15. See build.log for live output.
call build.bat -Offline -PythonVersion 3.15 >build.log 2>&1
set "BUILD_RESULT=%ERRORLEVEL%"
if not "%BUILD_RESULT%"=="0" (
    type build.log
    echo Build failed. Details saved in build.log.
    pause
) else (
    echo Built dist\MFind.exe and dist\MFindSetup.exe
    start "" explorer.exe /select,"%CD%\dist\MFindSetup.exe"
)
popd
exit /b %BUILD_RESULT%
