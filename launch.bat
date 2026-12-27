@echo off
chcp 65001 >nul
setlocal
set "dist=%~dp0prototype-gpui\dist"
if not exist "%dist%\千岁解压.exe" exit /b 2
if not exist "%dist%\chitose-engine\chitose-engine.exe" exit /b 3
if /i "%~1"=="--check" exit /b 0
if /i "%~1"=="--debug" (
    start "" /wait "%dist%\千岁解压.exe"
) else (
    start "" "%dist%\千岁解压.exe" %*
)
