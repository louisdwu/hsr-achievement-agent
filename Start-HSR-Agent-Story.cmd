@echo off
REM Local-only launcher; DO NOT include in upstream PRs.
setlocal
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\Start-HSR-Agent-Story.ps1" %*
exit /b %ERRORLEVEL%
