@echo off
call "%~dp0package.bat" --diagnostic
exit /b %errorlevel%
