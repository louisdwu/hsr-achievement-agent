@echo off
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Start-HSR-Agent-Story.ps1" %*
exit /b %ERRORLEVEL%
