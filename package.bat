@echo off
setlocal
cd /d "%~dp0"
set "SWITCH2CONNECT_DIAGNOSTIC_BUILD=0"
set "BUILD_WORK=build"
if /i "%~1"=="--diagnostic" (
    set "SWITCH2CONNECT_DIAGNOSTIC_BUILD=1"
    set "BUILD_WORK=build\diagnostic"
)
if defined SWITCH2CONNECT_UPSTREAM_EXE goto build
set "SWITCH2CONNECT_UPSTREAM_EXE=%CD%\build\upstream-v3.5\Switch2Connect_v3.5.exe"
if exist "%SWITCH2CONNECT_UPSTREAM_EXE%" goto build
if not exist "build\upstream-v3.5" mkdir "build\upstream-v3.5"
set "RELEASE_DOWNLOAD=%SWITCH2CONNECT_UPSTREAM_EXE%.%RANDOM%.download"
curl.exe --fail --location --retry 2 --output "%RELEASE_DOWNLOAD%" "https://github.com/TommyWabg/Switch2Connect/releases/download/v3.5/Switch2Connect_v3.5.exe"
if errorlevel 1 exit /b 1
move /y "%RELEASE_DOWNLOAD%" "build\upstream-v3.5\Switch2Connect_v3.5.exe" >nul
if errorlevel 1 exit /b 1
:build
python -m PyInstaller --noconfirm --workpath "%BUILD_WORK%" gui.spec
exit /b %errorlevel%
