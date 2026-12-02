@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run_rewrite.ps1" %*
exit /b %ERRORLEVEL%
