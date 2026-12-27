@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0prototype-gpui\build.ps1" %*
exit /b %errorlevel%
